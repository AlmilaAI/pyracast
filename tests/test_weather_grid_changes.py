import json
import re
from copy import copy
from dataclasses import replace
from datetime import UTC, date, datetime
from io import StringIO

import httpx
import pytest
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from psycopg import sql

from pyracast.accounts.authorization import Member
from pyracast.hosted_weather.contracts import contract_digest, evidence_values, run_contract_fields
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.grid_changes import classify_pair, classify_run_comparability
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    WeatherAcquisitionConflict,
    WeatherGridChange,
    WeatherGridDisposition,
)
from pyracast.hosted_weather.plan import DAY, HistoryItem
from pyracast.hosted_weather.rows import row_sha256, row_values
from pyracast.hosted_weather.selection import admissible_runs
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.hosted_weather.store import insert_run, reconcile_pending_availability, store_series
from pyracast.method_forecasts.grid_cells import (
    GridChangeSummary,
    grid_review_summary,
    inspect_weather_grid_archive,
    list_grid_changes,
    reconcile_weather_grid_changes,
)
from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.series import HOUR, HourWindow
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.hosted_weather import refuse_socket, seed_hosted_runs
from tests.support.method_issues import neutral_plant
from tests.support.trash_operations import sibling_plant
from tests.support.weather_acquisitions import (
    AT,
    FIXED,
    LATER,
    NAMED,
    POINT,
    START,
    grid_change,
    grid_run,
    purchase,
    series,
)
from tests.support.weather_loads import weather_answer

pytestmark = pytest.mark.django_db(transaction=True)


def _store(day: int, variant: str = "", version: int = 1) -> None:
    start = START + day * DAY
    item = HistoryItem(NAMED.model, NAMED.kind, start, HourWindow(start, start + 3 * DAY))
    fetched = start + version * DAY / 8
    reply = series(item, fetched, variant)
    assert store_series(item, reply, POINT, version=version, clock=lambda: fetched) == "stored"


def _open(at: datetime) -> int:
    report = delivery_health(at)
    assert "weather_grid_cell_changed" not in report.alarms
    return report.counts["weather_grid_cell_changed"]


@pytest.mark.parametrize("variant", ["latitude", "elevation"])
def test_a_changed_height_stays_open_beyond_fourteen_days_and_a_move_alone_opens_nothing(
    monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    neutral_plant(monkeypatch)
    _store(-1)
    _store(0, variant)

    open_changes = int(variant == "elevation")
    assert _open(START + DAY) == open_changes
    assert _open(START + 15 * DAY) == open_changes
    assert _open(START + 90 * DAY) == open_changes
    assert WeatherGridChange.objects.count() == 1


def test_same_initialisation_replacement_and_reversal_stay_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    neutral_plant(monkeypatch)
    _store(-1)
    _store(0, "elevation")
    _store(0, version=2)

    assert _open(START + DAY) == 2


def test_grid_change_count_is_independent_of_plant_count_and_plant_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store(-1)
    _store(0, "elevation")
    at = START + DAY
    empty = _open(at)
    system, plant = neutral_plant(monkeypatch)
    second = sibling_plant(system)
    Region.objects.filter(pk=second.region_id).update(latitude=39.001, longitude=35)
    shared = _open(at)
    for region_id in (plant.region_id, second.region_id):
        trash_region(Member(system.member), system.tenant.pk, region_id)
    assert purge_expired(timezone.now() + RETENTION + DAY) == {"regions": 2, "plants": 2}

    assert (empty, shared, _open(at)) == (1, 1, 1)


def _pairs() -> set[tuple[int, int]]:
    return set(WeatherGridChange.objects.values_list("before_id", "after_id"))


def test_provenance_transitions_equal_arrays_receipt_only_first_run_late_and_reversal() -> None:
    a = grid_run(START, fetched_at=AT)
    assert not _pairs()
    b = grid_run(START, fetched_at=LATER, cell_latitude=39.1, version=2)
    claim = purchase(NAMED, LATER)
    answer = settle_acquisition_attempt(claim.token, series(NAMED, LATER), clock=lambda: LATER)
    assert (answer.outcome, answer.stored_run_id) == ("reused_equal", a.pk)
    assert _pairs() == {(a.pk, b.pk)}
    assert HostedRun.objects.count() == 2
    c = grid_run(START, fetched_at=LATER, version=3)
    assert grid_review_summary() == GridChangeSummary(0, 0, 0, 0)
    d = grid_run(START, fetched_at=LATER, elevation_m=987, version=4)
    e = grid_run(START, fetched_at=LATER, cell_latitude=40, version=5)
    f = grid_run(START, fetched_at=LATER + HOUR, cell_latitude=40, version=6)
    assert len({run.sha256 for run in (a, b, c, d, e, f)}) == 1
    assert e.evidence.received_at != f.evidence.received_at
    assert e.fetched_at != f.fetched_at
    assert e.evidence.provenance_sha256 != f.evidence.provenance_sha256
    assert _pairs() == {(a.pk, b.pk), (b.pk, c.pk), (c.pk, d.pk), (d.pk, e.pk)}
    assert grid_review_summary() == GridChangeSummary(2, 1, 0, 0)
    assert [row.change_kind for row in list_grid_changes(status="all").items] == [
        "both",
        "height",
        "cell",
        "cell",
    ]


def test_late_middle_and_predecessor_preserve_the_reviewed_pair() -> None:
    first = grid_run(START, fetched_at=AT)
    last = grid_run(START + 2 * DAY, fetched_at=LATER, elevation_m=1010)
    original = WeatherGridChange.objects.get()
    _, actor = verified_admin()
    review = WeatherGridDisposition.objects.create(
        change=original,
        actor=actor,
        reason="history_checked",
        reviewed_at=LATER,
    )
    middle = grid_run(START + DAY, fetched_at=LATER + HOUR, cell_latitude=39.1)
    early = grid_run(START - DAY, fetched_at=LATER + 2 * HOUR, elevation_m=990)
    assert _pairs() == {
        (early.pk, first.pk),
        (first.pk, last.pk),
        (first.pk, middle.pk),
        (middle.pk, last.pk),
    }
    assert WeatherGridDisposition.objects.get() == review
    assert grid_review_summary() == GridChangeSummary(2, 1, 1, 1)
    assert list_grid_changes(status="reviewed").items[0].id == original.pk
    assert reconcile_weather_grid_changes().existing == 3
    assert reconcile_weather_grid_changes().created == 0
    assert grid_review_summary() == GridChangeSummary(2, 1, 1, 1)


def _raw(
    item: HistoryItem, *, version: int = 1, legacy: bool = False
) -> tuple[HostedRun, HostedRunEvidence]:
    received = item.window.start + 5 * DAY
    values = row_values(item, series(item, received))
    row = HostedRun(**values, version=version, sha256=row_sha256(values))
    return row, HostedRunEvidence(**evidence_values(row, received_at=None if legacy else received))


@pytest.mark.parametrize("legacy", [True, False])
def test_comparability_separates_contracts_requests_invalid_metadata_insufficient_and_negative_zero(
    legacy: bool,
) -> None:
    row, evidence = _raw(NAMED, legacy=legacy)
    assert classify_run_comparability(row, None) == "incompatible_contract"
    assert classify_run_comparability(row, evidence) == "comparable"
    for field, invalid_value in (
        ("contract_sha256", "f" * 64),
        ("contract", None),
        ("domain_evidence", {}),
        ("contract", {**evidence.contract, "latitude": "39.01"}),
        ("contract", {**evidence.contract, "first_hour": ""}),
        ("contract", {**evidence.contract, "run_time": None}),
    ):
        bad = copy(evidence)
        setattr(bad, field, invalid_value)
        assert classify_run_comparability(row, bad) == "incompatible_contract"
    if not legacy:
        evidence.contract["recorded_request"] = row.request
        assert classify_run_comparability(row, evidence) == "incompatible_contract"
        del evidence.contract["recorded_request"]
    for invalid in (91, float("inf"), float("-inf"), float("nan")):
        row.cell_latitude = invalid
        assert classify_run_comparability(row, evidence) == "invalid_metadata"
    row.cell_latitude = -0.0
    other = copy(row)
    other.cell_latitude = 0
    assert classify_pair(row, other) == "unchanged"
    request = row.request
    variables = evidence.contract["requested_variables"][:-1]
    evidence.contract["requested_variables"] = variables
    evidence.contract_sha256 = contract_digest(
        {
            k: v
            for k, v in evidence.contract.items()
            if k not in {*run_contract_fields(row), "recorded_request"}
        }
    )
    assert classify_run_comparability(row, evidence) == "incompatible_request"
    params = dict(request["params"])
    params["hourly"] = ",".join(variables)
    request["params"] = [list(pair) for pair in params.items()]
    assert classify_run_comparability(row, evidence) == "comparable"
    for key, value in (
        ("cell_selection", "nearest"),
        ("elevation", "900"),
        ("latitude", "NaN"),
        ("longitude", "1e9999999"),
        ("longitude", "no"),
        ("hourly", "changed"),
        ("ApiKey", ""),
    ):
        request["params"] = [list(pair) for pair in (params | {key: value}).items()]
        assert classify_run_comparability(row, evidence) == "incompatible_request"
    for bad_params in ([["a", "1"], ["a", "2"]], [["invalid"]], [["val", 2]]):
        request["params"] = bad_params
        assert classify_run_comparability(row, evidence) == "incompatible_request"
    request["host"] = "other"
    assert classify_run_comparability(row, evidence) == "incompatible_request"
    request.clear()
    assert classify_run_comparability(row, evidence) == "insufficient_evidence"


def test_distinct_series_never_bridge_an_invalid_observation() -> None:
    first = grid_run(START, fetched_at=AT)
    grid_run(START + 6 * HOUR, fetched_at=AT, cell_latitude=40)
    grid_run(START + DAY, fetched_at=AT, member="gfs_global", cell_latitude=41)
    for kind in ("fixed_24h", "fixed_48h"):
        fixed = replace(FIXED, kind=kind)
        reply = series(fixed, AT)
        assert store_series(fixed, reply, POINT) == "stored"
        later = replace(fixed, window=HourWindow(START, START + DAY))
        assert store_series(later, series(later, LATER, "elevation"), POINT) == "stored"
    for version in (1, 2):
        reply = fetch_history_item(
            NAMED,
            access_for("", production=False),
            POINT,
            now=lambda: AT,
            transport=httpx.MockTransport(weather_answer),
        )
        assert (
            store_series(
                NAMED,
                replace(reply, cell=replace(reply.cell, latitude=40 + version)),
                POINT,
                version=version,
            )
            == "stored"
        )
    assert grid_review_summary() == GridChangeSummary(2, 2, 0, 0)
    invalid, evidence = _raw(NAMED, version=2, legacy=True)
    invalid.elevation_m = float("nan")
    with transaction.atomic():
        insert_run(invalid, evidence, lambda: AT)
    after = grid_run(START + DAY, fetched_at=LATER, cell_latitude=42, elevation_m=1050)
    assert _pairs() >= {(first.pk, after.pk)}
    assert grid_review_summary() == GridChangeSummary(3, 3, 0, 0)
    summary = reconcile_weather_grid_changes()
    assert (
        summary.created,
        summary.existing,
        summary.invalid_metadata,
        summary.single_run_series,
    ) == (0, 4, 1, 2)


@pytest.mark.parametrize("item", [FIXED, NAMED])
def test_withheld_grid_conflicts_are_never_admitted(item: HistoryItem) -> None:
    old = purchase(item, AT)
    assert expire_weather_claim(old.pk, clock=lambda: LATER)
    new = purchase(item, LATER)
    settle_acquisition_attempt(new.token, series(item, LATER), clock=lambda: LATER)
    result = settle_acquisition_attempt(
        old.token, series(item, AT, "latitude"), clock=lambda: LATER
    )
    assert result.stored_run_id is None
    assert WeatherAcquisitionConflict.objects.get().conflict_kind == (
        "fixed_slot_conflict" if item == FIXED else "unordered_named_conflict"
    )
    assert not _pairs()
    assert reconcile_weather_grid_changes().single_run_series == 1


def test_database_triggers_forbid_mutations_and_invalid_grid_change_inserts() -> None:
    change = grid_change()
    _, actor = verified_admin()
    WeatherGridDisposition.objects.create(
        change=change, actor=actor, reason="cause_unknown", reviewed_at=AT
    )
    for table, col in (
        ("hosted_weather_weathergridchange", "detected_at"),
        ("hosted_weather_weathergriddisposition", "reviewed_at"),
    ):
        for query in (
            sql.SQL("UPDATE {} SET {}=now()").format(sql.Identifier(table), sql.Identifier(col)),
            sql.SQL("DELETE FROM {}").format(sql.Identifier(table)),
        ):
            with (
                pytest.raises(IntegrityError, match="immutable") as exc,
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute(query)
            assert getattr(exc.value.__cause__, "sqlstate", None) == "23514"
    other = grid_run(START + 2 * DAY, fetched_at=AT)
    same = grid_run(START + 2 * DAY + 6 * HOUR, fetched_at=AT, cell_latitude=39.1, elevation_m=1050)
    for value in (float("nan"), float("inf"), float("-inf"), -12001, 44331):
        row, _ = _raw(NAMED, version=HostedRun.objects.count())
        row.elevation_m = value
        seed_hosted_runs([row], legacy=True)
        _reject_pair(row.pk, other.pk)
    for before, after in (
        (change.after_id, change.before_id),
        (change.after_id, other.pk),
        (change.after_id, same.pk),
        (change.after_id, change.after_id),
    ):
        _reject_pair(before, after)


def _reject_pair(before: int, after: int) -> None:
    with (
        pytest.raises(IntegrityError, match="Invalid weather grid comparison") as exc,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "INSERT INTO hosted_weather_weathergridchange (before_id,after_id,detected_at) "
            "VALUES (%s,%s,now())",
            [before, after],
        )
    assert getattr(exc.value.__cause__, "sqlstate", None) == "23514"


@pytest.mark.parametrize("first", [0, 1])
def test_concurrent_inserts_unpublished_run_rollback_and_lock_order(first: int) -> None:
    def write(day: int) -> HostedRun:
        return grid_run(START + day * DAY, fetched_at=AT, cell_latitude=39 + day)

    a, b = behind_open_transaction(
        lambda: write(first), lambda: write(1 - first), expect_waiter="blocks"
    )
    assert _pairs() == ({(a.pk, b.pk)} if not first else {(b.pk, a.pk)})
    with transaction.atomic():
        write(2)
        assert len(_pairs()) == 2
        transaction.set_rollback(True)
    assert HostedRun.objects.count() == HostedRunEvidence.objects.count() == 2
    assert len(_pairs()) == 1


def test_a_failed_publication_does_not_lose_the_change(monkeypatch: pytest.MonkeyPatch) -> None:
    _store(0)

    def interrupted(*args: object, **kwargs: object) -> None:
        raise RuntimeError("publication interrupted")

    monkeypatch.setattr("pyracast.hosted_weather.store.publish_availability", interrupted)
    _store(1, "latitude")
    change = WeatherGridChange.objects.get()
    assert not HostedRunAvailability.objects.filter(run_id=change.after_id).exists()
    assert not admissible_runs(Mode.PAID, AT).filter(pk=change.after_id).exists()
    assert reconcile_pending_availability(clock=lambda: LATER) == 1
    assert not admissible_runs(Mode.PAID, AT).filter(pk=change.after_id).exists()
    assert admissible_runs(Mode.PAID, LATER).filter(pk=change.after_id).exists()
    assert WeatherGridChange.objects.get() == change


def test_archive_inspection_command_classifies_icon_transition_honestly_with_zero_provider_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 11, 29, tzinfo=UTC)
    for n, (lat, height) in enumerate(((39, 1000), (40, 1000), (40, 1050), (39, 1000), (39, 1000))):
        grid_run(
            start + n * DAY, fetched_at=start + (n + 1) * DAY, cell_latitude=lat, elevation_m=height
        )
    for version in range(2, 6):
        item = replace(NAMED, run_time=start, window=HourWindow(start, start + 3 * DAY))
        row, evidence = _raw(item, version=version)
        if version == 2:
            evidence.contract_sha256 = "f" * 64
        elif version == 3:
            row.request = {}
        elif version == 4:
            row.request["params"].append(["elevation", "122"])
        else:
            row.cell_longitude = 181
        with transaction.atomic():
            insert_run(row, evidence, None)
    monkeypatch.setattr(httpx.Client, "send", refuse_socket)
    output = StringIO()
    with CaptureQueriesContext(connection) as queries:
        call_command(
            "inspect_weather_grid_changes", "--model", "icon_global", "--json", stdout=output
        )
    report = json.loads(output.getvalue())
    assert not any(re.search(r"\b(INSERT|DELETE|UPDATE)\b", q["sql"]) for q in queries)
    assert not any(
        word in output.getvalue()
        for word in ("tenant", "plant", "latitude", "longitude", "request_id")
    )
    assert report["historical_archive_reconstruction"] == "unknown"
    assert report["transitions"] == dict.fromkeys(
        (
            "cell",
            "height",
            "both",
            "unchanged",
            "incompatible_contract",
            "incompatible_request",
            "insufficient_evidence",
            "invalid_metadata",
        ),
        1,
    )
    assert (report["open_occurrences"], report["reviewed_occurrences"], report["series"]) == (
        3,
        0,
        2,
    )
    group = next(g for g in report["groups"] if "cell" in g)
    assert (group["model"], group["mode"], group["kind"], group["utc_cycle"]) == (
        "icon_global",
        "paid",
        "single_run",
        0,
    )
    day = date(2026, 11, 30)
    assert inspect_weather_grid_archive(window_start=day, window_end=day).transitions == {"cell": 1}
    assert inspect_weather_grid_archive(model="gfs_global").series == 0
    with pytest.raises(CommandError, match="start date"):
        call_command(
            "inspect_weather_grid_changes", "--from-date", "2026-12-01", "--to-date", "2026-11-01"
        )


def test_settlement_retries_a_physical_collision_across_contracts_under_the_series_lock() -> None:
    earlier = grid_run(START - DAY, fetched_at=AT)
    claim = purchase(NAMED, AT)
    row, evidence = _raw(NAMED)
    evidence.contract["processing_generation"] = "other"
    evidence.contract_sha256 = contract_digest(
        {k: v for k, v in evidence.contract.items() if k not in run_contract_fields(row)}
    )

    def settle() -> list[str]:
        with CaptureQueriesContext(connection) as queries:
            result = settle_acquisition_attempt(
                claim.token, series(NAMED, AT, "latitude"), clock=lambda: LATER
            )
        assert result.outcome == "stored_usable"
        return [q["sql"] for q in queries]

    _, queries = behind_open_transaction(
        lambda: insert_run(row, evidence, None), settle, expect_waiter="blocks"
    )
    advisory = next(i for i, q in enumerate(queries) if "pg_advisory_xact_lock" in q)
    assert advisory < next(i for i, q in enumerate(queries) if q.startswith("SAVEPOINT"))
    assert any("ROLLBACK TO SAVEPOINT" in q for q in queries)
    second = HostedRun.objects.get(first_hour=START, version=2)
    assert _pairs() == {(earlier.pk, second.pk)}


def test_settlement_waits_for_a_direct_import_in_the_same_series() -> None:
    claim = purchase(NAMED, AT)
    earlier, result = behind_open_transaction(
        lambda: grid_run(START - DAY, fetched_at=AT),
        lambda: settle_acquisition_attempt(
            claim.token, series(NAMED, AT, "latitude"), clock=lambda: LATER
        ),
        expect_waiter="blocks",
    )
    assert result.outcome == "stored_usable"
    assert _pairs() == {(earlier.pk, result.stored_run_id)}


def test_reconciliation_only_adds_missing_pairs_and_keeps_the_first_detection_time() -> None:
    first, _ = _raw(NAMED)
    other, _ = _raw(NAMED, version=2)
    other.elevation_m += 1
    seed_hosted_runs([first, other])
    assert not _pairs()
    repair = reconcile_weather_grid_changes(now=LATER)
    assert (repair.created, repair.existing) == (1, 0)
    assert _pairs() == {(first.pk, other.pk)}
    again = reconcile_weather_grid_changes(now=LATER + DAY)
    assert (again.created, again.existing) == (0, 1)
    assert WeatherGridChange.objects.get().detected_at == LATER


def test_grid_details_only_project_confirmed_domain_timestamps() -> None:
    from pyracast.method_forecasts.grid_cells import get_grid_change_detail

    grid_run(START - DAY, fetched_at=AT, cell_latitude=40)
    row, evidence = _raw(NAMED, legacy=True)
    evidence.domain_evidence.update(
        hourly_attribution="invalid",
        observed_runs=[None, "unknown", "2026-02-31T12:00:00Z", AT.isoformat()],
    )
    with transaction.atomic():
        insert_run(row, evidence, None)
        assert reconcile_pending_availability() == 0
    change = WeatherGridChange.objects.get()
    detail = get_grid_change_detail(change.pk)
    assert detail is not None
    assert detail.change.after.legacy
    assert detail.change.after.hourly_attribution == ""
    assert detail.change.after.observed_runs == (AT,)
    _, actor = verified_admin()
    with (
        pytest.raises(IntegrityError, match="weathergriddisposition_reason_chk"),
        transaction.atomic(),
    ):
        WeatherGridDisposition.objects.create(
            change=change, actor=actor, reviewed_at=LATER, reason="invalid"
        )
