import json
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from io import StringIO
from typing import Any

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.core.management import call_command

from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import as_issued_report
from pyracast.method_forecasts.intraday_reads import intraday_accuracy_report
from pyracast.method_forecasts.outage_shadow import evaluate_outage_shadow
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.method_forecasts.status import status as method_status
from pyracast.notifications.mail import message_payload, render_message
from pyracast.notifications.models import (
    NotificationDelivery,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.preparation import compose
from tests.support.forecast_replay import (
    CANDIDATE,
    FIRST,
    READ_AT,
    ReplayPlant,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import LIVE_SLOT

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))


def _make_delivery(rp: ReplayPlant, scheduled_for: datetime) -> NotificationDelivery:
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=rp.system.region,
        defaults={
            "enabled": True,
            "language": "en",
            "times": ["10:00"],
            "effective_from": scheduled_for - timedelta(days=1),
        },
    )
    return NotificationDelivery.objects.create(
        region_revision=rp.system.binding.region_revision,
        schedule=schedule,
        language="en",
        scheduled_for=scheduled_for,
        available_at=scheduled_for,
        preparation_deadline=scheduled_for + timedelta(minutes=15),
    )


def _snapshot_all_as_issued_readers(
    rp: ReplayPlant, delivery: NotificationDelivery, at: datetime, mail_at: datetime
) -> dict[str, Any]:
    rp.at(at)
    issue = rp.issue_on(FIRST)
    day_ahead = as_issued_report(rp.plant, FIRST, FIRST, at)
    intraday = intraday_accuracy_report(rp.plant, FIRST, FIRST, at)
    shadow = evaluate_outage_shadow(rp.plant, FIRST, FIRST, at)
    plan_verified = verified_plan_replays(rp.plant.pk, {issue.pk})
    status_data = method_status(rp.plant, 5)
    replay_out = StringIO()
    call_command(
        "replay_forecast_method",
        *rp.arguments(FIRST, FIRST, "--candidate", CANDIDATE, "--json"),
        stdout=replay_out,
    )
    rp.at(mail_at)
    prepared = compose(delivery, mail_at, plant=rp.plant)
    message = render_message(
        delivery,
        prepared.context,
        prepared_at=mail_at,
        stale=prepared.kind == PreparedMessageKind.SAVED_COMPLETE,
    )
    mail_bytes = message_payload(message)
    return {
        "issue_payloads": json.dumps(issue.payloads, sort_keys=True),
        "issue_steps": json.dumps(issue.steps, sort_keys=True),
        "day_ahead": repr(day_ahead),
        "intraday": repr(intraday),
        "shadow": json.dumps(shadow, sort_keys=True, default=str),
        "plan_verified": plan_verified,
        "status": json.dumps(status_data, sort_keys=True, default=str),
        "replay": replay_out.getvalue(),
        "mail_payload": json.dumps(mail_bytes, sort_keys=True),
    }


def _drain_forecast_updates(now: datetime) -> None:
    try:
        from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
        from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    except ImportError:
        return
    reconcile_forecast_updates(now)
    state_model = apps.get_model("plants", "ForecastUpdateState")
    for state in state_model.objects.filter(status__in=("pending", "retry")).order_by("pk"):
        deliver_forecast_update(state.pk, bypass_admission=True)


@pytest.mark.usefixtures("stable_workbook")
def test_all_seven_named_as_issued_readers_and_mail_stay_byte_identical(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    """Preservation guard: as-issued readers stay unchanged before and after forecast updates."""
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    rp.meters(
        FIRST, kind="settlement_injection", value="20", collected_at=READ_AT - timedelta(hours=2)
    )

    mail_at = LIVE_SLOT + timedelta(minutes=20)
    delivery = _make_delivery(rp, mail_at)
    before = _snapshot_all_as_issued_readers(rp, delivery, READ_AT, mail_at)

    # Record a late partial outage and run update reconciliation/delivery when available.
    late_at = READ_AT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, rp.system.region.timezone)
    rp.outage(start, end, recorded_at=late_at, effect="reduced_capacity", panels_mw=60.0)
    rp.at(late_at + timedelta(minutes=1))
    _drain_forecast_updates(late_at + timedelta(minutes=1))

    # Once MethodIssueVersion exists, verify versions committed before reading again.
    try:
        version_model = apps.get_model("plants", "MethodIssueVersion")
    except LookupError:
        pass
    else:
        assert version_model.objects.filter(plant=rp.plant).exists()

    after = _snapshot_all_as_issued_readers(rp, delivery, READ_AT, mail_at)
    assert after == before
