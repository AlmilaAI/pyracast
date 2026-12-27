from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts import inputs, issue
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.past_inputs import PastInputs
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from tests.support.centre_weather import keep_history
from tests.support.meter_periods import job_for, meter_source, snapshot_of
from tests.support.method_issues import capacity_of
from tests.support.morning import REFERENCE, TOMORROW, Morning, hold_run
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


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


def test_one_question_covers_the_columns_read_to_make_the_forecast(morning: Morning) -> None:
    morning.hold_previous()
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    morning.monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    morning.meter_day(TOMORROW - timedelta(days=2))
    plant = morning.plant
    site = inputs.WeatherSite(
        plant_facts(plant.region, morning.facts),
        morning.facts,
        capacity_of(plant),
        REFERENCE,
        Mode.PAID,
        "net_export",
    )
    configuration = plant.current_configuration
    assert configuration is not None
    previous = TOMORROW - timedelta(days=3)
    source = meter_source(plant, morning.system.member)
    job = job_for(source, configuration, "realtime_generation", previous, REFERENCE)
    snapshot_of(job, previous, REFERENCE)
    keep_history(site.plant.site, previous, TOMORROW)
    with CaptureQueriesContext(connection) as full:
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


def test_a_change_to_the_calculation_alone_changes_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    from pyracast.method_forecasts.past_build import BUILD, calculation_build

    read = Path.read_bytes

    def changed(path: Path) -> bytes:
        return read(path) + (b"\n" if path.name == "repaired_base.py" else b"")

    assert BUILD
    assert calculation_build() == BUILD
    monkeypatch.setattr(Path, "read_bytes", changed)
    assert calculation_build() != BUILD


def test_one_changed_bit_stops_all_plants_even_after_emptying_the_table(morning: Morning) -> None:
    from dataclasses import replace

    from pyracast.forecast_method.contract import DayDiagnostics, DayForecast
    from pyracast.method_forecasts import kept_past
    from pyracast.method_forecasts.models import KeptPast
    from tests.support.delivery_health import health_count

    first = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, 0.0, 0, 0), None)
    other = replace(first, diagnostics=replace(first.diagnostics, blend_mwh=-0.0))
    assert not kept_past.approved()
    kept_past.approve(morning.plant.pk)
    assert kept_past.approved()
    assert kept_past.compare(morning.plant.pk, first, first) == ""
    assert kept_past.compare(morning.plant.pk, first, other) == "day.diagnostics.blend_mwh"
    KeptPast.objects.all().delete()
    connection.close()
    kept_past.approve(morning.plant.pk + 1)
    assert not kept_past.approved()
    assert health_count("past_difference", REFERENCE) == 1


def test_a_replacement_under_the_same_identity_is_refused_before_publication(
    morning: Morning,
) -> None:
    from pyracast.method_forecasts import kept_past
    from pyracast.method_forecasts.models import KeptPast
    from pyracast.method_forecasts.past_build import BUILD

    plant = morning.plant
    site = inputs.WeatherSite(
        plant_facts(plant.region, morning.facts),
        morning.facts,
        capacity_of(plant),
        REFERENCE,
        Mode.PAID,
        "net_export",
    )
    source = PastInputs(site, TOMORROW, REFERENCE, REFERENCE)
    fingerprint = source.fingerprint()
    row = KeptPast.objects.create(
        plant=plant,
        target_date=TOMORROW,
        prepared_at=REFERENCE,
        members=b"members",
        inputs=fingerprint,
        selection=b"selected",
        build=BUILD,
        body=b"original",
    )
    candidate = kept_past.Candidate(
        source, fingerprint, bytes(row.selection), plant.region.tenant_id, ready=REFERENCE, used=row
    )
    kept_past.approve(plant.pk)
    assert candidate.current()
    KeptPast.objects.filter(pk=row.pk).update(body=b"changed")
    assert not candidate.current()
