import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import FrameType, SimpleNamespace

import numpy as np
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast import slow_statements
from pyracast.forecast_method.contract import Member
from pyracast.incidents.models import StopDecision, StopVerdict
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import inputs, issue, kept_past, past_build
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.past_build import BUILD, calculation_build, calculation_files
from pyracast.method_forecasts.past_inputs import PastInputs
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import PlantEvent, PlantEventAction
from pyracast.shared_correction.version import BasedDay
from tests.support.centre_weather import keep_history
from tests.support.meter_periods import job_for, meter_source, snapshot_of
from tests.support.method_issues import capacity_of
from tests.support.morning import REFERENCE, TODAY, TOMORROW, Morning, hold_run
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def silent_kept_past() -> None:
    pass


def _columns(reads: CaptureQueriesContext) -> set[tuple[str, str]]:
    # Let PostgreSQL resolve aliases, predicates, subqueries and expanded stars.
    queries = {
        item["sql"]
        for item in reads
        if item["sql"].startswith(("SELECT ", "WITH ")) and "set_config(" not in item["sql"]
    }
    with connection.cursor() as cursor:
        union = " UNION ALL ".join(
            f"SELECT count(*) FROM ({query}) q"  # noqa: S608
            for query in queries
        )
        cursor.execute("CREATE TEMP VIEW traced_reads AS " + union)
        cursor.execute("""
            SELECT DISTINCT c.relname, a.attname
            FROM pg_rewrite r
            JOIN pg_depend d ON d.classid='pg_rewrite'::regclass AND d.objid=r.oid
            JOIN pg_class c ON d.refobjid=c.oid AND d.refclassid='pg_class'::regclass
            JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=d.refobjsubid
            WHERE r.ev_class='traced_reads'::regclass AND c.relkind='r'
        """)
        result = set(cursor.fetchall())
        cursor.execute("DROP VIEW traced_reads")
    return result


@contextmanager
def _modules_run() -> Iterator[set[Path]]:
    """The files of the product whose functions are called."""
    names: set[str] = set()

    def note(frame: FrameType, *_: object) -> None:
        names.add(frame.f_code.co_filename)

    paths: set[Path] = set()
    before = sys.getprofile()
    sys.setprofile(note)
    try:
        yield paths
    finally:
        sys.setprofile(before)
        product = Path(slow_statements.__file__).parent
        paths.update(Path(name) for name in names if Path(name).is_relative_to(product))


def _site(morning: Morning) -> inputs.WeatherSite:
    return inputs.WeatherSite(
        plant_facts(morning.plant.region, morning.facts),
        morning.facts,
        capacity_of(morning.plant),
        REFERENCE,
        Mode.PAID,
        "net_export",
    )


def _stop_judged_later(morning: Morning) -> None:
    StopDecision.objects.create(
        plant=morning.plant,
        starts_at=REFERENCE - timedelta(days=3),
        ends_at=REFERENCE - timedelta(days=3) + timedelta(hours=2),
        still_standing=False,
        verdict=StopVerdict.PRICE,
        evidence={"proven": []},
        engine_version="1",
        decided_at=REFERENCE + timedelta(minutes=5),
    )


def _market_connection_ended_later(morning: Morning) -> None:
    event = PlantEvent.objects.create(
        plant=morning.plant, action=PlantEventAction.EPIAS_DISCONNECTED
    )
    PlantEvent.objects.filter(pk=event.pk).update(created_at=REFERENCE + timedelta(minutes=5))


def _newer_reading(morning: Morning) -> None:
    morning.meter_day(TODAY - timedelta(days=1))


def _tomorrow_outage(morning: Morning) -> None:
    from pyracast.incidents.models import IncidentKind, OutageEffect, PlantIncident

    config = morning.plant.current_configuration
    assert config is not None
    start, _ = local_day_bounds(TOMORROW, morning.plant.region.timezone)
    PlantIncident.objects.create(
        plant=morning.plant,
        kind=IncidentKind.MAINTENANCE,
        effect=OutageEffect.PLANT_STOPPED,
        starts_at=start + timedelta(hours=10),
        ends_at=start + timedelta(hours=13),
        created_by=morning.system.member,
        declared_configuration=config,
    )


def _tomorrow_capacity(morning: Morning) -> None:
    from dataclasses import replace

    from pyracast.plants.capacity import capacity_rows, latest_capacity, record_capacity
    from pyracast.plants.models import CapacityOrigin

    current = latest_capacity(morning.plant.pk)
    assert current is not None
    existing = list(capacity_rows(current))
    record_capacity(
        morning.plant,
        [
            *existing,
            replace(
                existing[-1],
                entry=existing[-1].entry + 1,
                first_day=TOMORROW,
                dc_capacity_mw=120.0,
            ),
        ],
        actor=morning.system.member,
        origin=CapacityOrigin(current.origin),
        revision=current.revision + 1,
        recorded_at=REFERENCE,
    )


@pytest.mark.parametrize(
    "change",
    [
        _stop_judged_later,
        _market_connection_ended_later,
        _newer_reading,
        _tomorrow_outage,
        _tomorrow_capacity,
    ],
)
def test_what_the_calculation_reads_past_its_moment_stops_the_publication(
    morning: Morning, change: Callable[[Morning], None]
) -> None:
    cutoff = REFERENCE + timedelta(minutes=1)
    question = PastInputs(_site(morning), TODAY, cutoff, cutoff)
    before = question.fingerprint()
    assert question.fingerprint() == before
    change(morning)
    after = question.fingerprint()
    assert after != before
    # Readings after the learning window, outages and capacity rows leave Fingerprint.past
    # equal (judged by effect on the learnt period) while always stopping publication.
    assert (after.past == before.past) == (
        change in (_newer_reading, _tomorrow_outage, _tomorrow_capacity)
    )


def test_one_question_covers_the_columns_read_to_make_the_forecast(morning: Morning) -> None:
    morning.hold_previous()
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    morning.monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    morning.meter_day(TOMORROW - timedelta(days=2))
    plant = morning.plant
    site = _site(morning)
    configuration = plant.current_configuration
    assert configuration is not None
    previous = TOMORROW - timedelta(days=3)
    source = meter_source(plant, morning.system.member)
    job = job_for(source, configuration, "realtime_generation", previous, REFERENCE)
    snapshot_of(job, previous, REFERENCE)
    keep_history(site.plant.site, previous, TOMORROW)
    with CaptureQueriesContext(connection) as full, _modules_run() as run:
        inputs.latest_site_facts(plant.pk, plant.region, as_of=REFERENCE)
        inputs.history_refusal(site, (TOMORROW,), issue.HISTORY_THRESHOLDS, as_of=REFERENCE)
        prepared = inputs.prepare(site, REFERENCE, {})
        prepared.centre(TOMORROW, issue.SERVED[0].version)
        issue.compute_rows(site, configuration, prepared, lambda: 0.0)
    with CaptureQueriesContext(connection) as question:
        PastInputs(site, TOMORROW, REFERENCE, REFERENCE).fingerprint()
    assert len(question) == 1
    needed = _columns(full)
    assert ("plants_productionobservation", "energy_mwh") in needed
    assert ("metering_epiassnapshot", "readings") in needed
    assert ("weather_centres_centrerun", "content") in needed
    assert not needed - _columns(question)
    assert any(path.name == "repaired_base.py" for path in run)
    only_measures = Path(slow_statements.__file__)
    assert run - calculation_files() == {only_measures}


@pytest.mark.parametrize(
    ("touched", "same"),
    [
        ("settings.py", True),
        ("platform_admin/navigation.py", True),
        ("outreach/pack_evidence.py", True),
        ("method_forecasts/past_delivery.py", True),
        ("method_forecasts/background_admission.py", True),
        ("plants/day_overlays.py", True),
        ("plants/production_import_review.py", True),
        ("incidents/stop_decisions.py", True),
        ("metering/jobs.py", True),
        ("metering/code_state.py", True),
        ("background/claims.py", True),
        ("forecast_method/irradiance.py", False),
        ("forecast_method/weather_selection.py", False),
        ("shared_correction/repaired_base.py", False),
        ("shared_correction/last_days.py", False),
        ("shared_correction/centre_version.py", False),
        ("shared_correction/open_blend_v7_trees.npz", False),
        ("method_forecasts/past_codec.py", False),
        ("method_forecasts/past_inputs.py", False),
        ("method_forecasts/past_preparation.py", False),
        ("method_forecasts/kept_past.py", False),
        ("plants/present_version.py", False),
        ("plants/false_zeros.py", False),
        ("plants/measurements.py", False),
        ("incidents/evidence.py", False),
        ("plants/capacity.py", False),
    ],
)
def test_a_change_to_the_calculation_alone_changes_the_build(
    monkeypatch: pytest.MonkeyPatch, touched: str, *, same: bool
) -> None:
    target = past_build._ROOT / touched
    assert target.is_file()
    read = Path.read_bytes

    def changed(path: Path) -> bytes:
        return read(path) + (b"\n" if path == target else b"")

    assert BUILD
    monkeypatch.setattr(Path, "read_bytes", changed)
    assert (calculation_build() == BUILD) == same


def test_only_effective_timezone_settings_change_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.conf import settings
    from django.test import override_settings

    assert BUILD
    with override_settings(
        DEFAULT_FROM_EMAIL="other@example.com",
        SESSION_COOKIE_AGE=1234,
    ):
        assert calculation_build() == BUILD
    with override_settings(TIME_ZONE="Europe/Istanbul"):
        assert calculation_build() != BUILD
    with override_settings(USE_TZ=False):
        assert calculation_build() != BUILD
    databases = {
        **settings.DATABASES,
        "default": {**settings.DATABASES["default"], "TIME_ZONE": "Europe/Istanbul"},
    }
    monkeypatch.setattr(
        past_build,
        "settings",
        SimpleNamespace(TIME_ZONE=settings.TIME_ZONE, USE_TZ=settings.USE_TZ, DATABASES=databases),
    )
    assert calculation_build() != BUILD


def test_build_fails_closed_when_entry_or_settings_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    monkeypatch.setattr(past_build, "_ENTRIES", (*past_build._ENTRIES, "method_forecasts/nope.py"))
    assert past_build.known_build() == b""
    monkeypatch.undo()

    class Unconfigured:
        def __getattr__(self, name: str) -> object:
            raise ImproperlyConfigured(name)

    monkeypatch.setattr(past_build, "settings", Unconfigured())
    assert past_build.known_build() == b""
    monkeypatch.undo()

    monkeypatch.setattr(
        past_build,
        "settings",
        SimpleNamespace(TIME_ZONE=123, USE_TZ=settings.USE_TZ, DATABASES=settings.DATABASES),
    )
    assert past_build.known_build() == b""

    for invalid_databases in (None, {"default": None}):
        monkeypatch.setattr(
            past_build,
            "settings",
            SimpleNamespace(
                TIME_ZONE=settings.TIME_ZONE, USE_TZ=settings.USE_TZ, DATABASES=invalid_databases
            ),
        )
        assert past_build.known_build() == b""


def test_one_changed_bit_stops_its_plant_and_the_operator_can_stop_all(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    from dataclasses import replace

    from pyracast.accounts.models import ServiceCursor
    from pyracast.forecast_method.contract import DayDiagnostics, DayForecast
    from pyracast.method_forecasts.models import KeptPast
    from tests.support.delivery_health import health_count

    first = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, 0.0, 0, 0), None)
    other = replace(first, diagnostics=replace(first.diagnostics, blend_mwh=-0.0))
    assert not kept_past.approved(morning.plant.pk)
    kept_past.approve(kept_past.begin_judge(morning.plant.pk))
    assert kept_past.approved(morning.plant.pk)
    assert kept_past.compare(kept_past.begin_judge(morning.plant.pk), first, first) == ""
    caplog.set_level("CRITICAL")
    assert (
        kept_past.compare(kept_past.begin_judge(morning.plant.pk), first, other, morning=TODAY)
        == "day.diagnostics.blend_mwh"
    )
    assert any(
        f"past_difference morning={TODAY} plant={morning.plant.pk}" in message
        for message in caplog.messages
    )
    steps = np.array([1.0, np.nan])
    based = [
        BasedDay(TOMORROW, "issued", (), (), first.diagnostics, None, uncapped_mw=mw)
        for mw in (steps, steps * 1, -steps)
    ]
    assert kept_past.first_difference(based[0], based[1]) == ""
    assert kept_past.first_difference(based[0], based[2]) == "day.uncapped_mw"
    KeptPast.objects.all().delete()
    connection.close()
    kept_past.approve(kept_past.begin_judge(morning.plant.pk + 1))
    assert not kept_past.approved(morning.plant.pk)
    assert health_count("past_difference", timezone.now()) == 1
    # A manually inserted cursor with model defaults (last_item_id=0) also stops reuse.
    other_plant = morning.plant.pk + 1
    assert kept_past.approved(other_plant)
    ServiceCursor.objects.create(scope=kept_past.PAST_DIFFERENCE, updated_at=REFERENCE)
    assert not kept_past.approved(other_plant)
    assert kept_past._approval_state(other_plant, lock=True) == kept_past.PAST_DIFFERENCE
    assert health_count("past_difference", timezone.now()) == 2


def test_a_replacement_under_the_same_identity_is_refused_before_publication(
    morning: Morning,
) -> None:
    from pyracast.method_forecasts.models import KeptPast

    plant = morning.plant
    source = PastInputs(_site(morning), TOMORROW, REFERENCE, REFERENCE)
    fingerprint = source.fingerprint()
    row = KeptPast.objects.create(
        plant=plant,
        target_date=TOMORROW,
        prepared_at=REFERENCE,
        members=b"members",
        inputs=fingerprint.past,
        selection=b"selected",
        build=BUILD,
        body=b"original",
    )
    candidate = kept_past.Candidate(
        source, fingerprint, bytes(row.selection), plant.region.tenant_id, ready=REFERENCE, used=row
    )
    kept_past.approve(kept_past.begin_judge(plant.pk))
    assert candidate.current()
    KeptPast.objects.filter(pk=row.pk).update(body=b"changed")
    assert not candidate.current()
    KeptPast.objects.filter(pk=row.pk).update(body=b"original")
    assert candidate.current()
    _market_connection_ended_later(morning)
    assert not candidate.current()
    assert candidate.reason == "inputs"


def test_a_build_that_cannot_be_read_leaves_the_kept_past_unused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        past_build, "distribution", lambda name: SimpleNamespace(version="1", files=None)
    )
    assert past_build.known_build() == b""


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (1, 1.0),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        ((1, 2), (1, 2, 3)),
    ],
)
def test_values_of_another_shape_differ(left: object, right: object) -> None:
    assert kept_past.first_difference(left, left) == ""
    assert kept_past.first_difference(left, right) == "day"


def test_effective_power_empty_when_no_learnt_days_precede_cutoff() -> None:
    assert kept_past._effective_power(
        (), (), (), TODAY, TODAY - timedelta(days=1), "Europe/Istanbul"
    ) == (b"", b"")


def test_trial_may_serve_falls_back_when_approval_table_is_locked() -> None:
    from pyracast.accounts.models import ServiceCursor
    from tests.support.refused_tables import locked

    kept_past.approve(kept_past.begin_judge(1))
    with locked(ServiceCursor._meta.db_table):
        assert not kept_past.Trial().may_serve(1)


def test_build_scope_preserves_approval_across_unrelated_change_and_invalidates_math_change(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.models import KeptPast

    plant = morning.plant
    source = PastInputs(_site(morning), TOMORROW, REFERENCE, REFERENCE)
    fingerprint = source.fingerprint()
    KeptPast.objects.create(
        plant=plant,
        target_date=TOMORROW,
        prepared_at=REFERENCE,
        members=b"members",
        inputs=fingerprint.past,
        selection=b"selected",
        build=BUILD,
        body=b"stored",
    )
    kept_past.approve(kept_past.begin_judge(plant.pk))
    assert kept_past.approved(plant.pk)

    read = Path.read_bytes

    def build_after_touch(relative: str) -> bytes:
        target = past_build._ROOT / relative
        assert target.is_file()
        with monkeypatch.context() as patch:
            patch.setattr(
                Path, "read_bytes", lambda path: read(path) + (b"\n" if path == target else b"")
            )
            return calculation_build()

    unrelated_build = build_after_touch("plants/production_import_review.py")
    assert unrelated_build == BUILD
    assert KeptPast.objects.filter(plant=plant, build=unrelated_build).count() == 1
    assert kept_past.Trial().may_serve(plant.pk)

    math_build = build_after_touch("shared_correction/last_days.py")
    assert math_build != BUILD
    with monkeypatch.context() as patch:
        patch.setattr(kept_past, "BUILD", math_build)
        patch.setattr(kept_past, "_JUDGED", "past:" + math_build.hex()[:48])
        patch.setattr(kept_past, "_OPEN", f"past:{math_build.hex()[:32]}:j:")
        patch.setattr(kept_past, "_DIFFERED", f"past:{math_build.hex()[:32]}:d:")
        assert not kept_past.approved(plant.pk)
        assert not kept_past.Trial().may_serve(plant.pk)
        assert KeptPast.objects.filter(plant=plant, build=math_build).count() == 0
