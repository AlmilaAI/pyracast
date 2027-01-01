import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import FrameType, SimpleNamespace

import numpy as np
import pytest
from django.db import DatabaseError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast import slow_statements
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.incidents.models import StopDecision, StopVerdict
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import inputs, issue, kept_past, past_build
from pyracast.method_forecasts.gate import gate_run, history_candidates, horizons
from pyracast.method_forecasts.past_build import BUILD, calculation_build, calculation_files
from pyracast.method_forecasts.past_inputs import (
    QUESTION,
    Fingerprint,
    PastInputs,
    _parameters,
    fingerprints,
)
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import PlantEvent, PlantEventAction, ProductionObservation
from pyracast.shared_correction.version import BasedDay
from pyracast.weather_centres.runs import morning_run
from tests.support.centre_weather import keep_history, light_for_today, stored_run
from tests.support.meter_periods import job_for, meter_source, snapshot_of
from tests.support.method_issues import capacity_of
from tests.support.morning import AFTER, REFERENCE, TODAY, TOMORROW, Morning, hold_run
from tests.support.morning import morning as morning
from tests.support.shared_correction import SITE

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
    covered = _columns(question)
    assert ("plants_productionobservation", "energy_mwh") in needed
    assert ("metering_epiassnapshot", "readings") in needed
    assert ("weather_centres_centrerun", "content") in needed
    assert ("weather_centres_centrerun", "layout") in needed
    assert ("weather_centres_centrerun", "layout") in covered
    assert ("weather_centres_centrerun", "layout_sha256") in covered
    assert not needed - covered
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
    from django.conf import LazySettings, settings

    monkeypatch.setattr(past_build, "_ENTRIES", (*past_build._ENTRIES, "method_forecasts/nope.py"))
    assert past_build.known_build() == b""
    monkeypatch.undo()

    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    monkeypatch.setattr(past_build, "settings", LazySettings())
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
    unused = kept_past.Candidate(
        source, fingerprint, bytes(row.selection), plant.region.tenant_id, ready=REFERENCE
    )
    assert not unused.current()
    assert unused.reason == "not_approved"
    candidate = kept_past.Candidate(
        source, fingerprint, bytes(row.selection), plant.region.tenant_id, ready=REFERENCE, used=row
    )
    assert not candidate.current()
    assert candidate.reason == "not_approved"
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


def _legacy_hex_fingerprint(
    site: inputs.WeatherSite, day: date, known: datetime, cutoff: datetime
) -> Fingerprint:
    """Independent reference matching the pre-optimization single-day hex bit(64) query."""

    def readings(first: str, last: str, start: str, end: str) -> tuple[str, str]:
        return (
            f"""s.id, s.attempt, s.target_date, s.source_kind, s.provider_plant, s.endpoint,
               s.normalization_policy, s.collected_at, s.available_at, s.content_sha256,
               s.complete, s.configuration_id, s.connection_id, s.job_id, s.meter_publication_id,
               s.xmin, pg_column_size(s.readings), j.*, p.*, e.id, e.provider, e.product,
               e.market_zone, e.provider_identifier, e.energy_unit, e.edition_key,
               e.supplied_revision, e.content_sha256, e.normalization_contract, e.wire_start_day,
               e.wire_end_day, e.period_start, e.period_end, e.period_complete, e.day_completeness,
               e.expected_hours, e.reported_hours, e.first_acquired_at, w.*
               FROM metering_epiassnapshot s JOIN metering_epiascollectionjob j ON j.id=s.job_id
               LEFT JOIN metering_meterpublication p ON p.id=s.meter_publication_id
               LEFT JOIN metering_meteredition e ON e.id=p.edition_id
               LEFT JOIN metering_meterwithdrawal w ON w.edition_id=e.id
                 AND w.effective_at<=%(cutoff)s
               WHERE j.plant_id=%(plant)s AND s.target_date BETWEEN %({first})s AND %({last})s
               AND s.available_at<=%(cutoff)s AND s.collected_at<=%(cutoff)s""",
            f"""o.* FROM plants_productionobservation o WHERE o.plant_id=%(plant)s
               AND o.created_at<=%(cutoff)s AND o.ends_at>%({start})s AND o.starts_at<%({end})s""",
        )

    past_sources = (
        """p.id, p.region_id, p.current_configuration_id, p.parameters_revision,
           p.forecast_interval_minutes, r.*, t.*
           FROM plants_plant p JOIN regions_region r ON r.id=p.region_id
           JOIN accounts_tenant t ON t.id=r.tenant_id WHERE p.id=%(plant)s""",
        """l.* FROM regions_regionlocationchangerequest l
           JOIN plants_plant p ON l.region_id=p.region_id WHERE p.id=%(plant)s""",
        """c.* FROM plants_plantconfiguration c
           WHERE c.plant_id=%(plant)s AND c.created_at<=%(cutoff)s""",
        """f.*, w.* FROM plants_plantmethodfacts f
           LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=f.source_run_id
           AND w.withdrawn_at<=%(known)s WHERE f.plant_id=%(plant)s""",
        """v.*, w.* FROM plants_plantfactsvalidity v
           LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=v.source_run_id
           AND w.withdrawn_at<=%(known)s
           WHERE v.plant_id=%(plant)s AND v.confirmed_at<=%(known)s""",
        """e.*, e.created_at<=%(cutoff)s FROM plants_plantevent e WHERE e.plant_id=%(plant)s
           AND e.action IN ('epias_connected','epias_disconnected')""",
        """c.* FROM metering_epiasconnection c WHERE c.plant_id=%(plant)s""",
        """r.* FROM metering_epiasconnectionrevision r
           JOIN metering_epiasconnection c ON c.id=r.connection_id
           WHERE c.plant_id=%(plant)s AND r.connected_at<=%(cutoff)s""",
        """e.* FROM metering_epiasmeterevidence e
           JOIN metering_epiasconnection c ON c.id=e.connection_id
           WHERE c.plant_id=%(plant)s AND e.effective_at<=%(cutoff)s AND e.known_at<=%(cutoff)s""",
        *readings("first", "last", "start", "end"),
        """s.*, s.withdrawn_at<=%(cutoff)s, s.decided_at<=%(cutoff)s FROM incidents_stopdecision s
           WHERE s.plant_id=%(plant)s""",
        """c.*, c.reviewed_at<=%(cutoff)s FROM incidents_outagecandidate c
           WHERE c.plant_id=%(plant)s""",
        """r.id, r.xmin, r.sha256, r.model, r.mode, r.kind, r.first_hour, r.hour_count, r.run_time,
           r.fetched_at, r.version, r.elevation_m, r.cell_latitude, r.cell_longitude,
           pg_column_size(r.ghi), pg_column_size(r.dhi), pg_column_size(r.dni),
           pg_column_size(r.temperature_2m), pg_column_size(r.wind_speed_10m),
           e.*, a.*, w.* FROM hosted_weather_hostedrun r
           JOIN hosted_weather_hostedrunevidence e ON e.run_id=r.id
           JOIN hosted_weather_hostedrunavailability a ON a.run_id=r.id
           LEFT JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id=r.id
           WHERE r.latitude=%(lat)s AND r.longitude=%(lon)s AND r.mode=%(mode)s
           AND a.available_at<=%(known)s AND (w.run_id IS NULL OR w.withdrawn_at>%(known)s)
           AND ((r.kind='fixed_24h' AND r.first_hour<%(end)s)
             OR (r.kind='single_run' AND r.first_hour<=%(latest)s))
           AND r.first_hour>=%(oldest)s""",
        """c.id, c.xmin, c.ctid, c.sha256, pg_column_size(c.content), c.source, c.starts_at, c.day,
           c.road, sha256(jsonb_send(c.layout)), pg_column_size(c.layout), c.first_seen_at,
           c.downloaded_bytes, c.seconds, c.part, c.gap, c.published_at, c.read_at
           FROM weather_centres_centrerun c
           WHERE c.day BETWEEN %(first)s AND %(last)s
           AND c.gap='' AND c.published_at<=%(known)s AND (c.read_at<=%(known)s OR c.part=0)""",
    )
    effect_sources = (
        """c.*, r.* FROM plants_plantcapacity c
           LEFT JOIN plants_plantcapacityrow r ON r.capacity_id=c.id WHERE c.plant_id=%(plant)s""",
        """a.* FROM plants_plantcapacityarray a
           JOIN plants_plantcapacityrow r ON r.id=a.row_id
           JOIN plants_plantcapacity c ON c.id=r.capacity_id WHERE c.plant_id=%(plant)s""",
        """a.* FROM plants_plantcapacitystation a
           JOIN plants_plantcapacityrow r ON r.id=a.row_id
           JOIN plants_plantcapacity c ON c.id=r.capacity_id WHERE c.plant_id=%(plant)s""",
        """i.*, r.*, r.created_at<=%(cutoff)s FROM incidents_plantincident i
           LEFT JOIN incidents_incidentrevision r ON r.incident_id=i.id
           WHERE i.plant_id=%(plant)s""",
    )
    selects = []
    for index, source in enumerate(
        (*past_sources, *effect_sources, *readings("next", "newest", "end", "newest_end"))
    ):
        columns, tables = " ".join(source.split()).split(" FROM ", 1)
        selects.append(
            f"SELECT {index} AS source, encode(sha256(record_send(ROW({columns}))), 'hex') AS h "  # noqa: S608
            f"FROM {tables}"
        )
    sql = (
        "WITH hashes AS MATERIALIZED ("  # noqa: S608
        + " UNION ALL ".join(selects)
        + """)
        SELECT source, count(*), sum(('x'||left(h,16))::bit(64)::bigint),
               sum(('x'||substr(h,17,16))::bit(64)::bigint)
        FROM hashes GROUP BY source ORDER BY source"""
    )
    tomorrow = horizons(site.slot, site.plant.timezone)[0]
    first = site.facts.history_from
    last = day - timedelta(days=METER_LAG_DAYS)
    start, _ = local_day_bounds(first, site.plant.timezone)
    _, end = local_day_bounds(last, site.plant.timezone)
    newest = tomorrow - timedelta(days=1)
    _, newest_end = local_day_bounds(newest, site.plant.timezone)
    params = {
        "plant": site.facts.plant_id,
        "mode": site.mode.value,
        "lat": coordinate_decimal(site.point.latitude),
        "lon": coordinate_decimal(site.point.longitude),
        "first": first,
        "last": last,
        "start": start,
        "end": end,
        "next": last + timedelta(days=1),
        "newest": newest,
        "newest_end": newest_end,
        "oldest": min(t for m in Member for t in history_candidates(m, site.slot, first, tomorrow)),
        "latest": max(t for m in Member for t in history_candidates(m, site.slot, last, tomorrow)),
        "known": known,
        "cutoff": cutoff,
    }
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    past = [row for row in rows if row[0] < len(past_sources)]
    publication = [row for row in rows if row[0] >= len(past_sources)]
    return Fingerprint(
        sha256(repr(past).encode()).digest(),
        sha256(repr(publication).encode()).digest(),
    )


def test_batched_fingerprints_match_hex_reference_and_single_day(morning: Morning) -> None:
    morning.hold_previous()
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    morning.monkeypatch.setattr(timezone, "now", lambda: REFERENCE - timedelta(minutes=2))
    plant = morning.plant
    configuration = plant.current_configuration
    assert configuration is not None
    site = _site(morning)

    # Seed snapshots across both learnt-past and newer-reading windows.
    source = meter_source(plant, morning.system.member)
    for target in (TODAY - timedelta(days=3), TODAY - timedelta(days=1), TODAY):
        job = job_for(source, configuration, "realtime_generation", target, REFERENCE)
        snapshot_of(job, target, REFERENCE - timedelta(minutes=1))

    # Seed an observation spanning the midnight cutoff between TODAY's past and newer windows
    # so the same physical row belongs to both source 10 and source 20 for TODAY.
    today_last = TODAY - timedelta(days=METER_LAG_DAYS)
    _, boundary = local_day_bounds(today_last, plant.region.timezone)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=boundary - timedelta(minutes=30),
        ends_at=boundary + timedelta(minutes=30),
        energy_mwh=5.5,
        source="Plant meter",
        recorded_by=morning.system.member,
    )
    morning.meter_day(TODAY)
    keep_history(site.plant.site, TODAY - timedelta(days=3), AFTER)
    _stop_judged_later(morning)
    _market_connection_ended_later(morning)
    _tomorrow_outage(morning)
    _tomorrow_capacity(morning)

    cutoff = REFERENCE
    known = REFERENCE

    # Empty day list runs zero queries.
    with CaptureQueriesContext(connection) as empty_reads:
        assert fingerprints(site, (), known, cutoff) == {}
    assert not empty_reads

    # Multi-day contiguous batch runs one query and matches both legacy hex and single-day.
    contiguous = (TODAY, TOMORROW, AFTER)
    with CaptureQueriesContext(connection) as batch_reads:
        batched = fingerprints(site, contiguous, known, cutoff)
    assert len(batch_reads) == 1
    assert set(batched) == set(contiguous)
    for day in contiguous:
        legacy = _legacy_hex_fingerprint(site, day, known, cutoff)
        single = PastInputs(site, day, known, cutoff).fingerprint()
        assert batched[day] == legacy
        assert single == legacy
    # Distinct days have distinct windows (boundary-spanning row + newer readings differ).
    assert batched[TODAY] != batched[TOMORROW]
    assert batched[TOMORROW] != batched[AFTER]

    # Reversed order and duplicates produce identical digests.
    assert fingerprints(site, (AFTER, TODAY, TOMORROW, TODAY), known, cutoff) == batched

    # Non-contiguous days and empty history (last < first) match legacy hex bit-for-bit.
    empty_history_day = site.facts.history_from
    assert empty_history_day - timedelta(days=METER_LAG_DAYS) < site.facts.history_from
    spread = (empty_history_day, TODAY - timedelta(days=4), AFTER + timedelta(days=3))
    spread_batched = fingerprints(site, spread, known, cutoff)
    for day in spread:
        assert spread_batched[day] == _legacy_hex_fingerprint(site, day, known, cutoff)
        assert spread_batched[day] == PastInputs(site, day, known, cutoff).fingerprint()

    # Column coverage on the multi-day statement covers every column single-day covers.
    with CaptureQueriesContext(connection) as single_reads:
        PastInputs(site, TOMORROW, known, cutoff).fingerprint()
    assert _columns(batch_reads) == _columns(single_reads)


def test_binary_fingerprint_distinguishes_signed_zero_and_handles_dst_boundaries(
    morning: Morning,
) -> None:
    plant = morning.plant
    configuration = plant.current_configuration
    assert configuration is not None
    site = _site(morning)

    # Region.latitude is float8 (hashed in source 0 without xmin/ctid):
    # writing +0.0 twice keeps the digest equal, while IEEE-754 -0.0 changes it.
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE regions_region SET latitude = '0.0'::float8 WHERE id = %s",
            [plant.region_id],
        )
    positive = fingerprints(site, (TODAY, TOMORROW), REFERENCE, REFERENCE)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE regions_region SET latitude = '0.0'::float8 WHERE id = %s",
            [plant.region_id],
        )
    assert fingerprints(site, (TODAY, TOMORROW), REFERENCE, REFERENCE) == positive
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE regions_region SET latitude = '-0.0'::float8 WHERE id = %s",
            [plant.region_id],
        )
    negative = fingerprints(site, (TODAY, TOMORROW), REFERENCE, REFERENCE)
    assert negative[TODAY].past != positive[TODAY].past
    assert negative[TOMORROW].past != positive[TOMORROW].past
    assert negative[TODAY] == _legacy_hex_fingerprint(site, TODAY, REFERENCE, REFERENCE)

    # Verify DST spring-forward (23h) and fall-back (25h) boundaries in Europe/Berlin.
    plant.region.timezone = "Europe/Berlin"
    plant.region.save(update_fields=["timezone"])
    for slot_day_date in (date(2026, 3, 30), date(2026, 10, 26)):
        slot = datetime(
            slot_day_date.year, slot_day_date.month, slot_day_date.day, 5, 40, tzinfo=UTC
        )
        dst_site = inputs.WeatherSite(
            plant_facts(plant.region, morning.facts),
            morning.facts,
            capacity_of(plant),
            slot,
            Mode.PAID,
            "net_export",
        )
        dst_days = (
            slot_day_date,
            slot_day_date + timedelta(days=1),
            slot_day_date + timedelta(days=2),
        )
        dst_boundary_start, dst_boundary_end = local_day_bounds(
            slot_day_date - timedelta(days=1), "Europe/Berlin"
        )
        ProductionObservation.objects.create(
            plant=plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=dst_boundary_start,
            ends_at=dst_boundary_start + timedelta(hours=1),
            energy_mwh=3.25,
            source="Plant meter",
            recorded_by=morning.system.member,
            is_current=False,
        )
        ProductionObservation.objects.create(
            plant=plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=dst_boundary_end - timedelta(minutes=30),
            ends_at=dst_boundary_end + timedelta(minutes=30),
            energy_mwh=4.5,
            source="Plant meter",
            recorded_by=morning.system.member,
            is_current=False,
        )
        now_dst = timezone.now() + timedelta(minutes=1)
        dst_batch = fingerprints(dst_site, dst_days, now_dst, now_dst)
        for day in dst_days:
            assert dst_batch[day] == _legacy_hex_fingerprint(dst_site, day, now_dst, now_dst)
            assert dst_batch[day] == PastInputs(dst_site, day, now_dst, now_dst).fingerprint()


def test_fingerprint_on_empty_tables_matches_single_day(morning: Morning) -> None:
    site = _site(morning)
    days = (TODAY, TOMORROW, AFTER)
    batched = fingerprints(site, days, REFERENCE, REFERENCE)
    for day in days:
        assert batched[day] == _legacy_hex_fingerprint(site, day, REFERENCE, REFERENCE)
        assert batched[day] == PastInputs(site, day, REFERENCE, REFERENCE).fingerprint()


def _centrerun_digest_and_size(run_id: int) -> tuple[bytes, bytes, int]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT layout_sha256, sha256(jsonb_send(layout)), pg_column_size(layout)
            FROM weather_centres_centrerun
            WHERE id = %s
            """,
            [run_id],
        )
        row = cursor.fetchone()
    assert row is not None
    return bytes(row[0]), bytes(row[1]), int(row[2])


def _centrerun_scan_buffers(plan: dict[str, object]) -> int:
    total = 0
    stack: list[dict[str, object]] = [plan]
    while stack:
        node = stack.pop()
        if node.get("Relation Name") == "weather_centres_centrerun":
            hit = node.get("Shared Hit Blocks", 0)
            read = node.get("Shared Read Blocks", 0)
            assert isinstance(hit, int)
            assert isinstance(read, int)
            total += hit + read
        children = node.get("Plans")
        if isinstance(children, list):
            stack.extend(child for child in children if isinstance(child, dict))
    return total


def test_centrerun_layout_sha256_tracks_edits_and_eliminates_toast_hits(morning: Morning) -> None:
    from pyracast.weather_centres.models import CentreRun

    site = _site(morning)
    target = TODAY - timedelta(days=METER_LAG_DAYS)
    keep_history(site.plant.site, target, target)
    run = CentreRun.objects.filter(day=target, gap="").order_by("id").first()
    assert run is not None

    original_layout = {
        "shape": [1, 24],
        "per_unit": 100,
        "points": [[39.1234, 32.5678]],
        "tag": "alpha1",
    }
    CentreRun.objects.filter(pk=run.pk).update(layout=original_layout)
    original_digest, computed_digest, original_size = _centrerun_digest_and_size(run.pk)
    assert len(original_digest) == 32
    assert original_digest == computed_digest
    before = PastInputs(site, TODAY, REFERENCE, REFERENCE).fingerprint()

    # PostgreSQL refuses direct writes to the GENERATED ALWAYS column.
    with pytest.raises(DatabaseError), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE weather_centres_centrerun SET layout_sha256 = %s WHERE id = %s",
            [b"\x00" * 32, run.pk],
        )

    # Same-size value edit keeps pg_column_size(layout) identical while changing layout_sha256.
    same_size_value = {**original_layout, "tag": "alpha2"}
    CentreRun.objects.filter(pk=run.pk).update(layout=same_size_value)
    val_digest, val_computed, val_size = _centrerun_digest_and_size(run.pk)
    assert val_size == original_size
    assert val_digest == val_computed
    assert val_digest != original_digest
    after_value = PastInputs(site, TODAY, REFERENCE, REFERENCE).fingerprint()
    assert after_value.past != before.past

    # Same-size key rename updates layout_sha256 and invalidates the fingerprint.
    same_size_key = {k if k != "tag" else "kag": v for k, v in original_layout.items()}
    CentreRun.objects.filter(pk=run.pk).update(layout=same_size_key)
    key_digest, key_computed, key_size = _centrerun_digest_and_size(run.pk)
    assert key_size == original_size
    assert key_digest == key_computed
    assert key_digest not in {original_digest, val_digest}
    after_key = PastInputs(site, TODAY, REFERENCE, REFERENCE).fingerprint()
    assert after_key.past not in {before.past, after_value.past}

    # Raw SQL nested edit (bypassing Django ORM) still updates layout_sha256 and invalidates.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE weather_centres_centrerun
            SET layout = jsonb_set(layout, '{points,0,0}', '39.9999'::jsonb)
            WHERE id = %s
            """,
            [run.pk],
        )
    nested_digest, nested_computed, _ = _centrerun_digest_and_size(run.pk)
    assert nested_digest == nested_computed
    assert nested_digest not in {original_digest, val_digest, key_digest}
    after_nested = PastInputs(site, TODAY, REFERENCE, REFERENCE).fingerprint()
    assert after_nested.past not in {before.past, after_value.past, after_key.past}

    # Restoring the original JSONB restores the exact original 32-byte layout_sha256.
    CentreRun.objects.filter(pk=run.pk).update(layout=original_layout)
    restored_digest, _, _ = _centrerun_digest_and_size(run.pk)
    assert restored_digest == original_digest

    # Store an incompressible TOASTed layout (> 30 KB) and prove QUESTION avoids TOAST reads.
    toasted_layout = {
        "shape": [1, 24],
        "per_unit": 100,
        "points": [[round(36.0 + i * 0.0017, 6), round(27.0 + i * 0.0023, 6)] for i in range(1500)],
    }
    CentreRun.objects.filter(pk=run.pk).update(layout=toasted_layout)
    toasted_digest, toasted_computed, toasted_size = _centrerun_digest_and_size(run.pk)
    assert toasted_digest == toasted_computed
    assert toasted_size > 8192

    params = _parameters(site, (TODAY,), REFERENCE, REFERENCE)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT pg_relation_size(c.reltoastrelid), i.indexrelid
            FROM pg_class c
            JOIN pg_index i ON i.indrelid = c.reltoastrelid
            WHERE c.relname = 'weather_centres_centrerun'
            """
        )
        toast_bytes, toast_index_oid = cursor.fetchone()
        assert toast_bytes > 0

        # Warm the cache once so both EXPLAIN plans reflect steady-state buffer touches.
        cursor.execute(QUESTION, params)
        cursor.fetchall()

        cursor.execute("SELECT pg_stat_get_xact_numscans(%s)", [toast_index_oid])
        scans_before_question = int(cursor.fetchone()[0])
        cursor.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {QUESTION}", params)
        question_plan = cursor.fetchone()[0][0]["Plan"]
        cursor.execute("SELECT pg_stat_get_xact_numscans(%s)", [toast_index_oid])
        scans_after_question = int(cursor.fetchone()[0])
        question_buffers = _centrerun_scan_buffers(question_plan)

        cursor.execute("SELECT pg_stat_get_xact_numscans(%s)", [toast_index_oid])
        scans_before_toasted = int(cursor.fetchone()[0])
        cursor.execute(
            """
            EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
            SELECT sha256(record_send(ROW(c.id, c.layout)))
            FROM weather_centres_centrerun c
            WHERE c.day BETWEEN %(first)s AND %(max_last)s
              AND c.gap='' AND c.published_at<=%(known)s AND (c.read_at<=%(known)s OR c.part=0)
            """,
            params,
        )
        toasted_buffers = _centrerun_scan_buffers(cursor.fetchone()[0][0]["Plan"])
        cursor.execute("SELECT pg_stat_get_xact_numscans(%s)", [toast_index_oid])
        scans_after_toasted = int(cursor.fetchone()[0])

    assert scans_after_question - scans_before_question == 0
    assert scans_after_toasted - scans_before_toasted >= 1
    assert toasted_buffers - question_buffers >= 4


def test_light_that_only_renewed_its_day_leaves_the_past_as_it_is(morning: Morning) -> None:
    site = _site(morning)
    run = morning_run(TODAY - timedelta(days=3))
    before = fingerprints(site, (TOMORROW,), REFERENCE, REFERENCE)

    light_for_today(SITE, run, 0.5).save()
    assert fingerprints(site, (TOMORROW,), REFERENCE, REFERENCE) == before

    stored_run(SITE, run, 0.5).save()
    assert fingerprints(site, (TOMORROW,), REFERENCE, REFERENCE) != before
