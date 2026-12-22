import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.serializers.json import DjangoJSONEncoder
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import DatedFacts, DatedLayout, Member, Site
from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER, open_blend_v2, open_blend_v3
from pyracast.hosted_weather.models import HostedRun
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import OutageReferenceDecision, OutageReferenceSource
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.inputs import prepare_recorded_issue, recorded_inputs_match
from pyracast.method_forecasts.outage_shadow import evaluate_outage_shadow
from pyracast.method_forecasts.outage_sources import current_reference_series
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.forecasting import forecast_payload
from pyracast.plants.models import MethodIssue, PlantMethodFacts
from pyracast.plants.outage_signals import OutageSignal
from pyracast.plants.transfer import transfer_model
from tests.support.method_issues import HISTORY_FROM, fake_version
from tests.support.morning import (
    AFTER,
    DAY,
    HOUR,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
)
from tests.support.morning import morning as morning
from tests.support.notifications import attached_sheet
from tests.support.open_blend import fixed_weather_inputs
from tests.support.outage_scan import decision_evidence
from tests.support.plant_operations import snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)

GOLDEN = Path(__file__).parent / "fixtures" / "method_issues" / "live_tracker_invariance.json"

# Expected open-blend-v2 figures for fixed_weather_inputs on 2026-11-30 and 2026-12-01.
# Compared with tight float tolerances because NumPy SIMD (AVX-512 SVML) and glibc libm
# differ by up to a few ULPs on transcendental ufuncs across Linux runners.
REAL_V2_EXPECTED_DAYS: tuple[
    tuple[date, datetime, float, float, int, int, tuple[tuple[str, float], ...]], ...
] = (
    (
        date(2026, 11, 30),
        datetime(2026, 11, 29, 21, tzinfo=UTC),
        0.6925575073,
        388.57349659,
        4429,
        395,
        (
            *(("blend", 0.0),) * 7,
            ("low_sun", 2.647004366),
            ("analog", 40.806105667),
            ("analog", 46.763304173),
            ("analog", 52.11047343),
            ("analog", 52.85706255),
            ("analog", 49.948014323),
            ("analog", 50.38670288),
            ("analog", 45.68919084),
            ("analog", 35.542260434),
            ("analog", 23.574385934),
            ("low_sun", 0.924986968),
            *(("blend", 0.0),) * 6,
        ),
    ),
    (
        date(2026, 12, 1),
        datetime(2026, 11, 30, 21, tzinfo=UTC),
        0.6925575073,
        389.159015913,
        4429,
        395,
        (
            *(("blend", 0.0),) * 7,
            ("low_sun", 2.619242802),
            ("analog", 41.004280716),
            ("analog", 47.369705862),
            ("analog", 52.192910163),
            ("analog", 53.24995719),
            ("analog", 50.18899777),
            ("analog", 50.711670704),
            ("analog", 45.708917268),
            ("analog", 35.778646566),
            ("analog", 23.683787997),
            ("low_sun", 0.923706871),
            *(("blend", 0.0),) * 6,
        ),
    ),
)


def _normalized_issue(row: MethodIssue, weather_ranks: dict[int, int]) -> dict[str, Any]:
    assert row.payloads is not None
    payloads = json.loads(json.dumps(row.payloads, cls=DjangoJSONEncoder))
    for payload in payloads.values():
        assert payload["configuration"]["id"] == row.configuration_id
        payload["configuration"]["id"] = 1
    inputs = json.loads(json.dumps(row.inputs, cls=DjangoJSONEncoder))
    inputs["weather_ids"] = [weather_ranks[pk] for pk in inputs["weather_ids"]]
    inputs["incident_revision_ids"] = list(range(1, len(inputs["incident_revision_ids"]) + 1))
    for target in inputs["target_runs"].values():
        target["id"] = weather_ranks[target["id"]]
    return {
        "status": row.status,
        "mode": row.mode,
        "origin": row.origin,
        "version": row.version,
        "target_date": row.target_date,
        "slot_at": row.slot_at,
        "reference_at": row.reference_at,
        "cutoff_at": row.cutoff_at,
        "issued_at": row.issued_at,
        "payloads": payloads,
        "outage_scenarios": row.outage_scenarios,
        "steps": row.steps,
        "inputs": inputs,
        "diagnostics": {
            key: value for key, value in row.diagnostics.items() if key != "compute_seconds"
        },
    }


def _sent_email(when: datetime, region_id: int) -> dict[str, Any]:
    delivery = NotificationDelivery.objects.get(schedule__region_id=region_id, scheduled_for=when)
    delivered = process_notification(delivery.pk, when)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    ((html, mimetype),) = message.alternatives
    assert mimetype == "text/html"
    assert isinstance(html, str)
    schedule = delivery.schedule
    link = f"/app/w/{schedule.region.tenant_id}/plants/{schedule.region_id}/"
    return {
        "scheduled_for": when,
        "subject": message.subject,
        "text": message.body.replace(link, "/app/w/1/plants/1/"),
        "html": html.replace(link, "/app/w/1/plants/1/"),
        "workbook": list(attached_sheet(message).values),
    }


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_live_tracker_morning_issue_email_shadow_and_reference_stay_unchanged(
    morning: Morning,
) -> None:
    configuration = morning.plant.current_configuration
    assert configuration is not None
    assert configuration.measurement_basis == "net_export"
    rows = capacity_rows(current_capacity(morning.plant.pk))
    assert len(rows) == 2
    assert all(row.inverter_capacity_mw is None for row in rows)
    assert all(row.storage.present is None for row in rows)
    assert all(row.other_generation.present is None for row in rows)

    morning.now = REFERENCE - HOUR
    morning.meter_day(TODAY - 2 * DAY, 15.0)
    morning.meter_day(TODAY - DAY, 18.0)
    outage_start, _ = local_day_bounds(TODAY - 2 * DAY, configuration.timezone)
    outage_end, _ = local_day_bounds(TODAY, configuration.timezone)
    save_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        kind="panels",
        title="One block offline",
        notes="",
        starts_at=outage_start,
        ends_at=outage_end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=80.0,
    )

    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)

    issued_rows = list(morning.rows())
    assert len(issued_rows) == 3
    assert [(row.target_date, row.version, row.status) for row in issued_rows] == [
        (TODAY, "open-blend-v4", "issued"),
        (TOMORROW, "open-blend-v4", "issued"),
        (AFTER, "open-blend-v4", "issued"),
    ]
    tomorrow_row = issued_rows[1]
    prepared = prepare_recorded_issue(tomorrow_row)
    assert recorded_inputs_match(tomorrow_row, prepared)
    assert prepared.inputs.plant.layouts_by_date == (
        DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),
    )
    assert prepared.inputs.plant.facts_by_date == (
        DatedFacts(HISTORY_FROM, 92.0, 70.0),
        DatedFacts(date(2026, 11, 30), 100.0, 76.0),
        DatedFacts(TODAY - 2 * DAY, 80.0, 76.0),
        DatedFacts(TODAY, 100.0, 76.0),
    )

    weather_ranks = {
        pk: rank
        for rank, pk in enumerate(HostedRun.objects.order_by("pk").values_list("pk", flat=True), 1)
    }

    email_at = REFERENCE + 50 * MINUTE
    morning.cycle(email_at)
    email = _sent_email(email_at, morning.system.region.pk)

    # Seed target-day production and a pending outage candidate to pin outage_shadow replay.
    morning.now = REFERENCE - HOUR
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    signal_day_start, _ = local_day_bounds(TODAY - 2 * DAY, configuration.timezone)
    starts = (signal_day_start + 9 * HOUR, signal_day_start + 10 * HOUR)
    signal = OutageSignal(
        kind="persistent_derating",
        starts_at=starts[0],
        ends_at=None,
        observed_through=starts[-1] + HOUR,
        severity=0.6,
        actual_mwh=4.0,
        expected_mwh=10.0,
        status="ongoing",
        evidence={
            "configuration_id": configuration.pk,
            "measurement_basis": configuration.measurement_basis,
            "meter_identity_revision_id": None,
            "reference_source": OutageReferenceSource.SOLCAST,
            "meter_sources": [],
            "comparison_intervals": [
                [begin.isoformat(), (begin + HOUR).isoformat()] for begin in starts
            ],
        },
        algorithm_version="trial-detector",
    )
    sync_signals(
        morning.plant.pk,
        signals=(signal,),
        evaluated_at=REFERENCE - HOUR,
        evidence_start=starts[0],
        evidence_end=REFERENCE - HOUR,
    )
    shadow_at = REFERENCE + 4 * DAY
    morning.now = shadow_at
    morning.meter_day(TOMORROW, 20.0)
    shadow = evaluate_outage_shadow(morning.plant, TOMORROW, TOMORROW, shadow_at)
    shadow["plant_id"] = 1
    for item in cast(list[dict[str, Any]], shadow["days"]):
        if item["issue_id"] is not None:
            item["issue_id"] = 1

    ref_series = sorted(
        (entry.reference_source, entry.reference_model)
        for entry in current_reference_series(morning.plant.pk)
    )
    snapshot = snapshot_for(morning.system, TOMORROW, collected_at=REFERENCE)
    model_version = transfer_model(configuration, None, rows)
    reference_payload = json.loads(
        json.dumps(
            forecast_payload(
                configuration,
                snapshot,
                None,
                TOMORROW,
                60,
                model_version=model_version,
                rows=rows,
            ),
            cls=DjangoJSONEncoder,
        )
    )
    reference_payload["configuration"]["id"] = 1
    reference_payload["provenance"]["snapshot_id"] = 1
    reference_payload["provenance"]["binding_id"] = 1

    record = {
        "digests": {
            key: prepared.manifest[key]
            for key in ("history_sha256", "meter_sha256", "facts_sha256", "layout_sha256")
        },
        "issues": [_normalized_issue(row, weather_ranks) for row in issued_rows],
        "email": email,
        "outage_shadow": shadow,
        "reference_series": ref_series,
        "reference_payload": reference_payload,
    }
    actual = (
        json.dumps(record, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )
    assert actual == GOLDEN.read_text(encoding="utf-8")


def test_live_tracker_real_open_blend_v2_output_and_digests_stay_unchanged() -> None:
    targets = (date(2026, 11, 30), date(2026, 12, 1))
    inputs = fixed_weather_inputs(targets, 395, Site(39, 35, 1000), "Europe/Istanbul")
    output = open_blend_v2(inputs)
    assert output.version == "open-blend-v2"
    assert len(output.days) == len(REAL_V2_EXPECTED_DAYS)
    for actual, (
        expected_day,
        first_hour,
        expected_level,
        expected_blend_mwh,
        expected_history_hours,
        expected_meter_days,
        expected_hours,
    ) in zip(output.days, REAL_V2_EXPECTED_DAYS, strict=True):
        assert actual.day == expected_day
        assert actual.status == "issued"
        assert actual.members_used == tuple(Member)
        assert dict(actual.diagnostics.levels) == pytest.approx(
            dict.fromkeys(Member, expected_level), rel=0, abs=1e-9
        )
        assert actual.diagnostics.blend_mwh == pytest.approx(expected_blend_mwh, rel=0, abs=1e-6)
        assert actual.diagnostics.analog_history_hours == expected_history_hours
        assert actual.diagnostics.meter_days == expected_meter_days
        assert len(actual.hours) == len(expected_hours)
        for offset, (hour, (expected_source, expected_power)) in enumerate(
            zip(actual.hours, expected_hours, strict=True)
        ):
            assert hour.start == first_hour + timedelta(hours=offset)
            assert hour.source == expected_source
            if expected_source == "blend":
                assert hour.power_mw == 0.0
            else:
                assert hour.power_mw == pytest.approx(expected_power, rel=0, abs=1e-6)
    v3_output = open_blend_v3(inputs)
    assert v3_output.version == "open-blend-v3"
    assert repr(v3_output.days) == repr(output.days)


def test_reconcile_leaves_enrolled_live_tracker_revisions_and_replay_digests_unchanged(
    morning: Morning,
) -> None:
    morning.now = REFERENCE - HOUR
    morning.meter_day(TODAY - 2 * DAY, 15.0)
    morning.meter_day(TODAY - DAY, 18.0)
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)

    before_revisions = list(
        PlantMethodFacts.objects.filter(plant=morning.plant)
        .order_by("revision")
        .values_list("pk", "revision", "altitude_m", "history_from", "actor_id", "reason")
    )
    issued = list(morning.rows())
    before_digests = [
        (
            row.target_date,
            row.inputs["history_sha256"],
            row.inputs["meter_sha256"],
            row.inputs["facts_sha256"],
            row.inputs["layout_sha256"],
        )
        for row in issued
    ]

    quiet = REFERENCE + 4 * HOUR
    morning.now = quiet
    dict(phases(register_actors(StubBroker()), quiet))["reconcile"]()

    after_revisions = list(
        PlantMethodFacts.objects.filter(plant=morning.plant)
        .order_by("revision")
        .values_list("pk", "revision", "altitude_m", "history_from", "actor_id", "reason")
    )
    assert after_revisions == before_revisions
    for row, expected in zip(issued, before_digests, strict=True):
        replayed = prepare_recorded_issue(row)
        assert recorded_inputs_match(row, replayed)
        assert (
            row.target_date,
            replayed.manifest["history_sha256"],
            replayed.manifest["meter_sha256"],
            replayed.manifest["facts_sha256"],
            replayed.manifest["layout_sha256"],
        ) == expected
