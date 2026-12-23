from datetime import timedelta

import pytest
from django.conf import LazySettings

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.regions.models import Region
from tests.support.forecast_replay import (
    DAY,
    HOUR,
    ReplayPlant,
    fixed_history,
    hourly_method,
    replay_plant,
)
from tests.support.method_issues import LIVE_SLOT, VERSION
from tests.support.notifications import member_set


def seed_replay_mail_plant(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    label: str,
    seed_weather: bool = True,
    language: str = "en",
) -> tuple[ReplayPlant, ReminderSchedule]:
    rp = replay_plant(monkeypatch, settings, label=label)
    Region.objects.filter(pk=rp.system.region.pk).update(approved_at=LIVE_SLOT - 2 * DAY)
    rp.system.region.refresh_from_db()
    first_hist = LIVE_SLOT.date() - timedelta(days=5)
    if seed_weather:
        fixed_history(first_hist, 12)
    rp.named_runs(LIVE_SLOT.date(), (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    rp.named_runs(LIVE_SLOT.date() + DAY, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    rp.named_runs(LIVE_SLOT.date() + 2 * DAY, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    for offset in range(1, 5):
        rp.meters(
            LIVE_SLOT.date() - timedelta(days=offset),
            collected_at=LIVE_SLOT - timedelta(days=offset) + 6 * HOUR,
        )
    rp.issue_with(hourly_method(VERSION, rp.issued_calls))
    rp.morning(LIVE_SLOT)
    CollectionJob.objects.update(
        status=CollectionJobStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )
    schedule = configure_reminders(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        expected_member_set=member_set(rp.system.tenant.pk),
        enabled=True,
        recipients=["trader@example.com"],
        language=language,
        now=LIVE_SLOT,
    )
    return rp, schedule
