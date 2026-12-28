import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.serializers.json import DjangoJSONEncoder
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import DatedFacts, DatedLayout
from pyracast.forecast_method.method import DEFAULT_TRACKER
from pyracast.hosted_weather.models import HostedRun
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.inputs import recorded_inputs_match
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.models import MethodIssue, PlantMethodFacts
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.method_email import fixed_stop_token as fixed_stop_token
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

pytestmark = pytest.mark.django_db(transaction=True)

GOLDEN = Path(__file__).parent / "fixtures" / "method_issues" / "live_tracker_invariance.json"


def _normalized_issue(row: MethodIssue, weather_ranks: dict[int, int]) -> dict[str, Any]:
    assert row.payloads is not None
    payloads = json.loads(json.dumps(row.payloads, cls=DjangoJSONEncoder))
    for payload in payloads.values():
        assert payload["configuration"]["id"] == row.configuration_id
        payload["configuration"]["id"] = 1
    inputs = json.loads(json.dumps(row.inputs, cls=DjangoJSONEncoder))
    added = [inputs.pop(name) for name in ("meter_state", "daylight", "weather_arrived_at")]
    assert isinstance(added[0], dict)
    assert all(added[1:])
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
            key: value
            for key, value in row.diagnostics.items()
            if key not in ("compute_seconds", "past")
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
def test_live_tracker_morning_issue_and_email_stay_unchanged(
    fixed_stop_token: None,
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
        (TODAY, "open-blend-v7", "issued"),
        (TOMORROW, "open-blend-v7", "issued"),
        (AFTER, "open-blend-v7", "issued"),
    ]
    tomorrow_row = issued_rows[1]
    prepared = prepare_recorded_issue(tomorrow_row)
    assert recorded_inputs_match(tomorrow_row, prepared)
    assert prepared.inputs.plant.layouts_by_date == (DatedLayout(HISTORY_FROM, (DEFAULT_TRACKER,)),)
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

    email_at = REFERENCE + 20 * MINUTE
    morning.cycle(email_at)
    email = _sent_email(email_at, morning.system.region.pk)

    record = {
        "digests": {
            key: prepared.manifest[key]
            for key in ("history_sha256", "meter_sha256", "facts_sha256", "layout_sha256")
        },
        "issues": [_normalized_issue(row, weather_ranks) for row in issued_rows],
        "email": email,
    }
    actual = (
        json.dumps(record, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )
    assert actual == GOLDEN.read_text(encoding="utf-8")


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
