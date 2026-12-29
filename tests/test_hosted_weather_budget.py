import re
from datetime import time, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import HostedRun, HostedRunRecheck
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.method_forecasts.weather_history_planning import quote_weather_history
from pyracast.method_forecasts.weather_history_progress import weather_history_progress
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.series_reads import SeriesReads, retrospective_plan_issue
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    HOUR,
    WeatherScenario,
    complete_horizon,
    seed_held,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def _no_arrays(queries: CaptureQueriesContext, *, reads: int = 1) -> None:
    weather_reads = [q["sql"] for q in queries if 'FROM "hosted_weather_hostedrun"' in q["sql"]]
    assert len(weather_reads) == reads
    assert not re.search(r'"(ghi|dni|dhi|temperature_2m|wind_speed_10m)"', " ".join(weather_reads))


def test_planning_a_year_of_young_versions_reads_one_summary_query(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(first=ANNUAL_FLOOR)
    weather.connect(plant)
    keys = complete_horizon(ANNUAL_FLOOR)
    seed_held(plant, keys)
    runs = list(HostedRun.objects.filter(kind="single_run"))
    for row in runs:
        row.pk = None
        row.version = 2
        row.fetched_at = min(row.first_hour + 6 * HOUR, AS_OF)
        row.dni[10] = None
    seed_hosted_runs(runs)
    with CaptureQueriesContext(connection) as queries:
        quote = quote_weather_history(plant, AS_OF)
    _no_arrays(queries)
    assert quote.total == quote.ready == len(keys)
    with CaptureQueriesContext(connection) as queries:
        progress = weather_history_progress(plant, AS_OF)
    _no_arrays(queries)
    assert progress.ready == quote.ready


def test_plan_comparison_checks_only_summaries(series_reads: SeriesReads) -> None:
    issues = {retrospective_plan_issue(series_reads, -i, time(8, 40)).pk for i in range(1, 5)}
    with CaptureQueriesContext(connection) as queries:
        verified = verified_plan_replays(series_reads.plant.pk, issues)
    assert verified.keys() == issues
    assert len(queries) == 2
    _no_arrays(queries)


def test_rechecks_never_cross_contracts(weather: WeatherScenario) -> None:
    plant = weather.plant(first=AS_OF.date() - timedelta(days=12))
    weather.connect(plant)
    before = quote_weather_history(plant, AS_OF)
    item = next(key for key in before.keys if key.kind == "single_run")
    receipt = HostedRunRecheck.objects.create(
        latitude=39,
        longitude=35,
        mode="paid",
        model=item.model,
        kind=item.kind,
        first_hour=item.window.start,
        contract_sha256="a" * 64,
        recorded_at=AS_OF,
        cause="mature_confirmed_absence",
        due_at=AS_OF + timedelta(days=30),
    )
    assert quote_weather_history(plant, AS_OF) == before
    receipt.contract_sha256 = contract_sha256("paid", item.model, item.kind)
    receipt.save()
    after = quote_weather_history(plant, AS_OF)
    assert after.keys == tuple(key for key in before.keys if key != item)
    assert after.awaiting_recheck == 1
    assert after.deferred_until == receipt.due_at


def test_settled_gaps_keep_the_ready_count_and_label_honest(weather: WeatherScenario) -> None:
    from django.utils.translation import override

    from pyracast.platform_admin.weather_history import preparation_label

    first = AS_OF.date() - timedelta(days=7)
    plant = weather.plant(first=first)
    weather.connect(plant)
    keys = complete_horizon(first)
    missing = next(
        key for key in keys if key.first_hour.date() == first and key.first_hour.hour == 0
    )
    seed_held(plant, complete_horizon(ANNUAL_FLOOR) - {missing})
    seed_held(plant, [missing], missing_hour=34)
    progress = weather_history_progress(plant, AS_OF)
    assert progress.ready + 1 == progress.total
    with override("en"):
        assert preparation_label(progress) == "Partial data"
    with override("tr"):
        assert preparation_label(progress) == "K\u0131smi veri"
    weather.reconcile()
    assert weather.feeds(plant).get().entry_complete_at == AS_OF
    assert weather.publish() == []
    assert not weather.requests


def test_altitude_discovery_filters_unavailable_and_unsuitable_runs_before_locking(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.contracts import contract_sha256, evidence_values
    from pyracast.hosted_weather.models import HostedRunAvailability, HostedRunEvidence
    from pyracast.method_forecasts.operator import (
        _facts_candidates,
        proposed_facts,
        reconcile_method_facts,
    )
    from pyracast.method_forecasts.slots import plant_morning_to_open
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.models import PlantMethodFacts

    plant = weather.plant()
    with CaptureQueriesContext(connection) as idle:
        assert reconcile_method_facts(AS_OF) == []

    def run(version: int) -> HostedRun:
        start = AS_OF.replace(hour=0, second=0) - 24 * HOUR
        return HostedRun(
            model="icon_global",
            kind="single_run",
            run_time=start,
            first_hour=start,
            version=version,
            hour_count=72,
            latitude=39,
            longitude=35,
            mode="paid",
            cell_latitude=39,
            cell_longitude=35,
            elevation_m=900,
            ghi=[100] * 72,
            dni=[100] * 72,
            dhi=[20] * 72,
            temperature_2m=[15] * 72,
            wind_speed_10m=[2] * 72,
            request={},
            fetched_at=AS_OF - HOUR,
            sha256=f"{version:064x}",
        )

    for index, digest in enumerate(
        ("f" * 64, contract_sha256("paid", "gfs_global", "fixed_48h"), None), 1
    ):
        row = run(index)
        row.save()
        evidence = evidence_values(row, received_at=AS_OF)
        if digest:
            evidence["contract_sha256"] = digest
        HostedRunEvidence.objects.create(run=row, **evidence)
        if digest:
            HostedRunAvailability.objects.create(run=row, available_at=AS_OF)
    other, late, empty, wind = map(run, range(4, 8))
    other.latitude = Decimal("39.01")
    late.fetched_at = AS_OF + HOUR
    for row in (empty, wind):
        row.ghi = row.dni = row.dhi = row.temperature_2m = [None] * 72
    empty.wind_speed_10m = [None] * 72
    seed_hosted_runs([other, late, empty, wind])
    invalid = []
    for i, height in enumerate((float("nan"), float("inf"), float("-inf"), -13000, 50000), 8):
        row = run(i)
        row.elevation_m = height
        invalid.append(row)
    north, east = run(13), run(14)
    north.cell_latitude = 91
    east.cell_longitude = float("nan")
    seed_hosted_runs([*invalid, north, east], legacy=True)
    assert _facts_candidates(AS_OF) == []
    with CaptureQueriesContext(connection) as rejected:
        assert reconcile_method_facts(AS_OF) == []
    assert len(rejected) == len(idle)
    assert not any("FOR UPDATE" in query["sql"] for query in rejected)

    def waiting(*, joined: int) -> None:
        with CaptureQueriesContext(connection) as reads:
            proposal = proposed_facts(plant, AS_OF.date(), as_of=AS_OF, mode=Mode.PAID)
        _no_arrays(reads, reads=1 + joined)
        assert (proposal.source_run_id, proposal.altitude_m) == (None, None)
        assert "Waiting for weather data." in weather.page(plant)
        assert plant_morning_to_open(plant.pk, AS_OF + 24 * HOUR) is None
        assert not PlantMethodFacts.objects.filter(plant=plant).exists()
        assert weather.requests == []

    waiting(joined=1)
    night, split = run(15), run(16)
    night.dhi = ([0.0] + [None] * 23) * 3
    split.dni = [12.0] * 36 + [None] * 36
    split.temperature_2m = [None] * 36 + [12.0] * 36
    seed_hosted_runs([night, split])
    assert [item.plant_id for item in _facts_candidates(AS_OF)] == [plant.pk]
    with CaptureQueriesContext(connection) as advisory:
        assert reconcile_method_facts(AS_OF) == []
    locks = [query["sql"] for query in advisory if "FOR UPDATE" in query["sql"]]
    assert len(locks) == 3
    assert all("NOWAIT" in sql for sql in locks)
    waiting(joined=1)
    valid = run(17)
    seed_hosted_runs([valid], legacy=True)
    with CaptureQueriesContext(connection) as usable:
        selected = proposed_facts(plant, AS_OF.date(), as_of=AS_OF, mode=Mode.PAID)
    _no_arrays(usable, reads=2)
    assert selected.source_run_id == valid.pk
    assert weather.requests == []


def test_inventory_selects_exact_hours_and_preserves_every_run_state(
    weather: WeatherScenario,
) -> None:
    from datetime import datetime

    from pyracast.hosted_weather.contracts import evidence_values
    from pyracast.hosted_weather.models import (
        HostedRunAvailability,
        HostedRunEvidence,
        HostedRunWithdrawal,
        WithdrawalReplacementState,
    )
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.selection import _inventory, summary
    from pyracast.openmeteo.access import Mode
    from pyracast.openmeteo.series import HourWindow, Model, Point
    from tests.support.api import verified_admin

    _, actor = verified_admin()
    point = Point(39.0, 35.0)
    base = AS_OF.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10)
    t0 = base
    t_middle = base + timedelta(days=5)
    t_last = base + timedelta(days=9)

    def make_run(
        *,
        model: Model,
        kind: str,
        first_hour: datetime,
        version: int = 1,
        elevation_m: float = 900.0,
        cell_latitude: float = 39.0,
        fetched_at: datetime | None = None,
        with_evidence: bool = True,
        digest: str | None = None,
        legacy: bool = False,
        available_at: datetime = AS_OF,
        with_availability: bool = True,
        withdrawn_at: datetime | None = None,
    ) -> HostedRun:
        hours = 72 if kind == "single_run" else 24
        row = HostedRun.objects.create(
            model=model,
            kind=kind,
            run_time=first_hour if kind == "single_run" else None,
            first_hour=first_hour,
            version=version,
            hour_count=hours,
            latitude=Decimal("39.00"),
            longitude=Decimal("35.00"),
            mode=Mode.PAID,
            cell_latitude=cell_latitude,
            cell_longitude=35.0,
            elevation_m=elevation_m,
            ghi=[100.0] * hours,
            dni=[100.0] * hours,
            dhi=[20.0] * hours,
            temperature_2m=[15.0] * hours,
            wind_speed_10m=[2.0] * hours,
            request={},
            fetched_at=fetched_at or (AS_OF - HOUR),
            sha256=f"{HostedRun.objects.count() + 1:064x}",
        )
        if with_evidence:
            ev = evidence_values(row, received_at=None if legacy else AS_OF)
            if digest is not None:
                ev["contract_sha256"] = digest
            HostedRunEvidence.objects.create(run=row, **ev)
        if with_availability:
            HostedRunAvailability.objects.create(run=row, available_at=available_at)
        if withdrawn_at is not None:
            HostedRunWithdrawal.objects.create(
                run=row,
                actor=actor,
                withdrawn_at=withdrawn_at,
                reason="test",
                replacement_state=WithdrawalReplacementState.NO_FEED,
            )
        return row

    # 1. Valid run + future withdrawal (still valid at AS_OF).
    valid_run = make_run(
        model=Model.ICON_GLOBAL, kind="single_run", first_hour=t0, withdrawn_at=AS_OF + HOUR
    )
    # 2. Same hour t0, different model NOT in plan -> must be ignored.
    make_run(model=Model.GFS_GLOBAL, kind="single_run", first_hour=t0)
    # 3. Intermediate hour NOT in plan -> excluded by SQL first_hour__in.
    make_run(model=Model.ICON_GLOBAL, kind="single_run", first_hour=t_middle)
    # 4. Withdrawn fixed_24h (blocked) and withdrawn single_run (not blocked).
    make_run(
        model=Model.ICON_GLOBAL,
        kind="fixed_24h",
        first_hour=t0,
        available_at=AS_OF - timedelta(minutes=10),
        withdrawn_at=AS_OF - timedelta(minutes=5),
    )
    make_run(
        model=Model.ECMWF_IFS025,
        kind="single_run",
        first_hour=t0,
        available_at=AS_OF - timedelta(minutes=10),
        withdrawn_at=AS_OF - timedelta(minutes=5),
    )
    # 5. Missing evidence on fixed_24h (blocked) and wrong contract on single_run (not blocked).
    make_run(model=Model.GFS_GLOBAL, kind="fixed_24h", first_hour=t0, with_evidence=False)
    make_run(model=Model.ECMWF_AIFS025_SINGLE, kind="single_run", first_hour=t0, digest="b" * 64)
    # 6. Pending: missing availability (no publication) and future availability (with publication).
    make_run(model=Model.ICON_GLOBAL, kind="single_run", first_hour=t_last, with_availability=False)
    make_run(
        model=Model.GFS_GLOBAL,
        kind="single_run",
        first_hour=t_last,
        available_at=AS_OF + timedelta(hours=2),
    )
    # 7. Invalid metadata: single_run -> invalid, fixed_24h -> blocked, legacy=True -> accepted.
    make_run(
        model=Model.ECMWF_IFS025,
        kind="single_run",
        first_hour=t_last,
        cell_latitude=95.0,
        fetched_at=AS_OF - timedelta(minutes=10),
    )
    make_run(model=Model.ECMWF_IFS025, kind="fixed_24h", first_hour=t_last, cell_latitude=95.0)
    legacy_run = make_run(
        model=Model.ECMWF_AIFS025_SINGLE,
        kind="fixed_24h",
        first_hour=t_last,
        cell_latitude=95.0,
        legacy=True,
    )

    plan = (
        HistoryItem(Model.ICON_GLOBAL, "single_run", t0, HourWindow(t0, t0 + timedelta(days=3))),
        HistoryItem(Model.ICON_GLOBAL, "fixed_24h", None, HourWindow(t0, t0 + timedelta(days=1))),
        HistoryItem(Model.ECMWF_IFS025, "single_run", t0, HourWindow(t0, t0 + timedelta(days=3))),
        HistoryItem(Model.GFS_GLOBAL, "fixed_24h", None, HourWindow(t0, t0 + timedelta(days=1))),
        HistoryItem(
            Model.ECMWF_AIFS025_SINGLE, "single_run", t0, HourWindow(t0, t0 + timedelta(days=3))
        ),
        HistoryItem(
            Model.ICON_GLOBAL, "single_run", t_last, HourWindow(t_last, t_last + timedelta(days=3))
        ),
        HistoryItem(
            Model.GFS_GLOBAL, "single_run", t_last, HourWindow(t_last, t_last + timedelta(days=3))
        ),
        HistoryItem(
            Model.ECMWF_IFS025, "single_run", t_last, HourWindow(t_last, t_last + timedelta(days=3))
        ),
        HistoryItem(
            Model.ECMWF_IFS025, "fixed_24h", None, HourWindow(t_last, t_last + timedelta(days=1))
        ),
        HistoryItem(
            Model.ECMWF_AIFS025_SINGLE,
            "fixed_24h",
            None,
            HourWindow(t_last, t_last + timedelta(days=1)),
        ),
    )

    with CaptureQueriesContext(connection) as queries:
        inv = _inventory(point, Mode.PAID, plan, AS_OF)

    _no_arrays(queries, reads=1)
    sql = queries[0]["sql"]
    assert '"hosted_weather_hostedrun"."first_hour" IN (' in sql
    assert "BETWEEN" not in sql
    assert t_middle.date().isoformat() not in sql
    assert inv.versions[("icon_global", "single_run", t0)] == [summary(valid_run)]
    assert inv.versions[("ecmwf_aifs025_single", "fixed_24h", t_last)] == [summary(legacy_run)]
    assert ("gfs_global", "single_run", t0) not in inv.physical
    assert ("icon_global", "single_run", t_middle) not in inv.physical
    assert inv.withdrawn == {
        ("icon_global", "fixed_24h", t0): AS_OF - timedelta(minutes=5),
        ("ecmwf_ifs025", "single_run", t0): AS_OF - timedelta(minutes=5),
    }
    assert inv.blocked == {
        ("icon_global", "fixed_24h", t0),
        ("gfs_global", "fixed_24h", t0),
        ("ecmwf_ifs025", "fixed_24h", t_last),
    }
    assert inv.pending == {
        ("icon_global", "single_run", t_last),
        ("gfs_global", "single_run", t_last),
    }
    assert inv.publication == {("gfs_global", "single_run", t_last): AS_OF + timedelta(hours=2)}
    assert inv.invalid == {
        ("ecmwf_ifs025", "single_run", t_last): (1, AS_OF - timedelta(minutes=10))
    }
