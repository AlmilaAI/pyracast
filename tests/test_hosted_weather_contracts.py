import json
from dataclasses import replace
from datetime import timedelta
from math import inf, nan
from pathlib import Path

import httpx
import pytest

from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.weather_selection import RunSummary, newest_complete
from pyracast.hosted_weather.contracts import contract_sha256, evidence_values, finite_mask
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import HostedRun, HostedRunAvailability, HostedRunEvidence
from pyracast.hosted_weather.plan import KINDS, HistoryItem
from pyracast.hosted_weather.rows import row_sha256, row_values
from pyracast.hosted_weather.selection import (
    admissible_runs,
    at_point,
    evaluate_held_weather,
    held_named_runs,
)
from pyracast.hosted_weather.store import store_series
from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries, Point
from tests.support.concurrency import behind_open_transaction
from tests.support.hosted_weather import POINT, RUN
from tests.support.weather_loads import weather_answer

HOUR = timedelta(hours=1)
NOW = RUN + 10 * HOUR


def test_stored_weather_contracts_keep_their_digests() -> None:
    fixture = Path(__file__).parent / "fixtures" / "hosted_weather_contracts.json"
    assert {
        f"{mode}/{model}/{kind}": contract_sha256(mode, model, kind)
        for mode in Mode
        for model in Model
        for kind in KINDS
    } == json.loads(fixture.read_bytes())


def _answer(fixed: bool = False) -> tuple[HistoryItem, ModelSeries]:
    item = HistoryItem(
        Model.GFS_GLOBAL,
        "fixed_24h" if fixed else "single_run",
        None if fixed else RUN,
        HourWindow(RUN, RUN + (24 if fixed else 72) * HOUR),
    )
    series = fetch_history_item(
        item,
        access_for("", production=False),
        POINT,
        now=lambda: NOW,
        transport=httpx.MockTransport(weather_answer),
    )
    return item, series


@pytest.mark.django_db(transaction=True)
def test_equal_weather_has_independent_returned_grid_and_receipt_provenance() -> None:
    item, series = _answer()
    shifted = replace(series, cell=replace(series.cell, latitude=40.5, elevation_m=600))
    for version, answer in enumerate((series, shifted), 1):
        assert store_series(item, answer, POINT, version=version, clock=lambda: NOW) == "stored"
    a, b = HostedRun.objects.order_by("version")
    assert a.sha256 == b.sha256
    assert a.evidence.contract_sha256 == b.evidence.contract_sha256
    assert a.evidence.provenance_sha256 != b.evidence.provenance_sha256
    assert a.evidence.domain_evidence == {
        "configured_domains": ["ncep_gfs013", "ncep_gfs025"],
        "hourly_attribution": "unattributed_multi_domain",
        "observed_runs": None,
    }
    assert (
        evidence_values(a, received_at=NOW + HOUR)["provenance_sha256"]
        != a.evidence.provenance_sha256
    )
    a.elevation_m += 1
    assert evidence_values(a, received_at=NOW)["provenance_sha256"] != a.evidence.provenance_sha256
    assert not at_point(admissible_runs(Mode.FREE, NOW), Point(39.01, 35)).exists()
    assert not admissible_runs(Mode.PAID, NOW).exists()
    assert not admissible_runs(Mode.FREE, NOW - HOUR).exists()
    assert admissible_runs(Mode.FREE, NOW).count() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fixed", [False, True])
def test_physical_collision_with_a_different_contract(fixed: bool) -> None:
    item, series = _answer(fixed)

    def hold() -> int:
        values = row_values(item, series)
        run = HostedRun.objects.create(**values, sha256=row_sha256(values))
        evidence = evidence_values(run, received_at=NOW)
        evidence["contract_sha256"] = "f" * 64
        HostedRunEvidence.objects.create(run=run, **evidence)
        HostedRunAvailability.objects.create(run=run, available_at=NOW)
        return run.pk

    def buy() -> str:
        return store_series(item, series, POINT, clock=lambda: NOW)

    original, result = behind_open_transaction(hold, buy, expect_waiter="blocks")
    assert result == ("slot_blocked" if fixed else "stored")
    assert not admissible_runs(Mode.FREE, NOW).filter(pk=original).exists()
    state = evaluate_held_weather(POINT, Mode.FREE, {item: (RUN.date(),)}, zone="UTC", cutoff=NOW)[
        item
    ]
    assert state.slot_blocked == fixed
    assert state.ready != fixed
    assert not state.buyable(NOW + HOUR)
    if not fixed:
        assert admissible_runs(Mode.FREE, NOW).get().version == 2
        assert buy() == "held"


@pytest.mark.parametrize("count", [24, 72])
def test_masks_agree_with_arrays_including_daylight_outside_the_run(count: int) -> None:
    values = [0.0, None, inf, nan, *([1.0] * (count - 4))]
    encoded = finite_mask(values)
    assert len(encoded) == count // 4
    assert int(encoded, 16) == (1 << count) - 15
    row = RunSummary(
        1, Member.GFS, "single_run", RUN, count, 1, NOW, NOW, 1000, "0" * 64, int(encoded, 16)
    )
    for index in range(-1, count + 1):
        start = RUN + index * HOUR
        expected = 0 <= index < count and (index == 0 or index >= 4)
        assert row.usable(start) == expected
        assert row.complete(frozenset({start})) == expected
    newer = replace(row, version=2, id=2, usable_mask=0)
    last = replace(row, version=3, id=3, usable_mask=1)
    assert newest_complete((newer, row, last), lambda _: frozenset({RUN})) == last
    assert newest_complete((last, newer, row), lambda _: frozenset({RUN + 5 * HOUR})) == row
    assert newest_complete((newer,), lambda _: frozenset()) is None
    assert contract_sha256("free", "gfs_global", "single_run") != contract_sha256(
        "paid", "gfs_global", "single_run"
    )


def test_request_receipt_requires_a_utc_clock() -> None:
    item, _ = _answer()
    clock = iter([RUN, RUN.replace(tzinfo=None)])
    with pytest.raises(ValueError, match="receipt clock"):
        fetch_history_item(
            item,
            access_for("", production=False),
            POINT,
            now=lambda: next(clock),
            transport=httpx.MockTransport(weather_answer),
        )


@pytest.mark.parametrize("coordinate", [inf, nan, -inf])
def test_nonfinite_coordinates_have_no_weather_key(coordinate: float) -> None:
    from pyracast.hosted_weather.points import coordinate_decimal

    with pytest.raises(ValueError, match="finite"):
        coordinate_decimal(coordinate)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fixed", [False, True])
def test_invalid_returned_metadata_keeps_provenance_but_cannot_fund_a_repair(fixed: bool) -> None:
    item, series = _answer(fixed)
    series = replace(series, cell=replace(series.cell, elevation_m=50000))
    assert store_series(item, series, POINT, clock=lambda: NOW) == "stored"
    assert HostedRunEvidence.objects.exists()
    assert not admissible_runs(Mode.FREE, NOW).exists()
    held = evaluate_held_weather(POINT, Mode.FREE, {item: (RUN.date(),)}, cutoff=NOW, zone="UTC")[
        item
    ]
    assert not held.ready
    assert held.slot_blocked == fixed
    assert not held.buyable(NOW + HOUR)


@pytest.mark.django_db(transaction=True)
def test_new_named_profile_uses_the_next_physical_version_across_holes() -> None:
    item, series = _answer()
    values = row_values(item, series)
    existing = HostedRun.objects.create(**values, version=3, sha256=row_sha256(values))
    assert store_series(item, series, POINT, clock=lambda: NOW) == "stored"
    assert admissible_runs(Mode.FREE, NOW).get().version == existing.version + 1


@pytest.mark.django_db(transaction=True)
def test_shared_fixed_coverage_clips_to_utc_but_named_runs_need_all_daylight() -> None:
    item, series = _answer(fixed=True)
    assert store_series(item, series, POINT, clock=lambda: NOW) == "stored"
    assert store_series(item, series, POINT, clock=lambda: NOW) == "held"
    days = (RUN.date(), (RUN + 24 * HOUR).date())
    held = evaluate_held_weather(
        POINT, Mode.FREE, {item: days}, cutoff=NOW, zone="Europe/Istanbul"
    )[item]
    assert held.ready
    row = held.versions[0]
    assert not row.complete(frozenset({RUN + 24 * HOUR}))


@pytest.mark.django_db(transaction=True)
def test_a_newer_incompatible_run_does_not_hide_a_compatible_version() -> None:
    item, series = _answer()
    assert store_series(item, series, POINT, clock=lambda: NOW) == "stored"
    values = row_values(item, series)
    other = HostedRun.objects.create(**values, version=2, sha256=row_sha256(values))
    evidence = evidence_values(other, received_at=NOW)
    evidence["contract_sha256"] = "f" * 64
    HostedRunEvidence.objects.create(run=other, **evidence)
    HostedRunAvailability.objects.create(run=other, available_at=NOW)
    key = (item.model, RUN)
    assert held_named_runs([key], [POINT], NOW, mode=Mode.FREE) == {
        key: {POINT: HostedRun.objects.get(version=1).pk}
    }
    assert store_series(item, series, POINT, clock=lambda: NOW) == "held"
    assert HostedRun.objects.count() == 2
    assert store_series(item, series, POINT, version=2, clock=lambda: NOW) == "stored"
    assert sorted(admissible_runs(Mode.FREE, NOW).values_list("version", flat=True)) == [1, 3]


@pytest.mark.django_db(transaction=True)
def test_a_valid_young_version_can_recover_after_invalid_metadata() -> None:
    item, series = _answer()
    invalid = replace(series, cell=replace(series.cell, elevation_m=50000))
    assert store_series(item, invalid, POINT, clock=lambda: NOW) == "stored"
    values = row_values(item, series)
    values["dni"][12] = None
    row = HostedRun.objects.create(**values, version=2, sha256=row_sha256(values))
    HostedRunEvidence.objects.create(run=row, **evidence_values(row, received_at=NOW))
    HostedRunAvailability.objects.create(run=row, available_at=NOW)
    held = evaluate_held_weather(POINT, Mode.FREE, {item: (RUN.date(),)}, cutoff=NOW, zone="UTC")[
        item
    ]
    assert [version.id for version in held.versions] == [row.pk]
    assert not held.ready
    assert held.buyable(NOW + HOUR)
