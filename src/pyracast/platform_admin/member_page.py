from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.models import UserSession
from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.utils import timezone
from django.utils.translation import gettext_lazy, pgettext_lazy

from pyracast.accounts.models import Membership, UserActivity, WorkspaceRole
from pyracast.accounts.sessions import expiry_reason
from pyracast.notifications.eligibility import notifiable_regions
from pyracast.notifications.models import ReminderSchedule, ReminderState
from pyracast.notifications.operations import list_refusal, recipient_limit
from pyracast.notifications.overview import reminder_state
from pyracast.notifications.recipients import (
    NO_MEMBERS,
    Resolved,
    effective,
    explicit_recipients,
    reads_people,
    recipient_keys,
    workspaces,
)
from pyracast.plants.models import Plant
from pyracast.platform_admin.member_labels import member_label
from pyracast.regions.models import active_region

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

_COMPUTER_MARKERS = ("Windows", "Mac OS X", "Macintosh", "Linux", "X11", "CrOS")


class ForecastMailStatus(StrEnum):
    ON = "on"
    STOPPED = "stopped"
    PAUSED = "paused"


FORECAST_MAIL_LABELS: dict[ForecastMailStatus, StrOrPromise] = {
    ForecastMailStatus.ON: pgettext_lazy("forecast email", "On"),
    ForecastMailStatus.STOPPED: pgettext_lazy("forecast email", "Stopped"),
    ForecastMailStatus.PAUSED: pgettext_lazy("forecast email", "Paused"),
}


@dataclass(frozen=True)
class OpenSession:
    device: StrOrPromise
    last_seen_at: datetime


@dataclass(frozen=True)
class MemberForecastMail:
    region_id: int
    plant_name: str
    workspace_name: str
    status: ForecastMailStatus
    status_label: StrOrPromise


def _persisted_last_use(user: User) -> datetime | None:
    try:
        return user.useractivity.last_used_at
    except UserActivity.DoesNotExist:
        return None


def effective_last_use(user: User, latest_session_at: datetime | None = None) -> datetime | None:
    moments = [
        moment
        for moment in (user.last_login, _persisted_last_use(user), latest_session_at)
        if moment is not None
    ]
    return max(moments, default=None)


def device_kind(user_agent: str) -> StrOrPromise:
    if "iPhone" in user_agent or ("Android" in user_agent and "Mobile" in user_agent):
        return pgettext_lazy("device kind", "Phone")
    if "iPad" in user_agent or "Android" in user_agent or "Tablet" in user_agent:
        return gettext_lazy("Tablet")
    if any(marker in user_agent for marker in _COMPUTER_MARKERS):
        return gettext_lazy("Computer")
    return gettext_lazy("Unknown device")


def _sign_in_methods(user: User) -> list[StrOrPromise]:
    methods: list[StrOrPromise] = []
    if user.has_usable_password():
        methods.append(pgettext_lazy("sign-in method", "Password"))
    authenticators = set(
        Authenticator.objects.filter(user=user).values_list("type", flat=True).distinct()
    )
    if Authenticator.Type.WEBAUTHN in authenticators:
        methods.append(pgettext_lazy("sign-in method", "Passkey"))
    providers = set(
        SocialAccount.objects.filter(user=user).values_list("provider", flat=True).distinct()
    )
    if "google" in providers:
        methods.append("Google")
    if "microsoft" in providers:
        methods.append("Microsoft")
    if Authenticator.Type.TOTP in authenticators:
        methods.append(gettext_lazy("Authenticator app"))
    return methods


def _open_sessions(user: User, now: datetime) -> tuple[list[OpenSession], datetime | None]:
    user_sessions = list(
        UserSession.objects.filter(user=user)
        .only("pk", "session_key", "user_agent", "last_seen_at")
        .order_by("-last_seen_at", "-pk")
    )
    if not user_sessions:
        return [], None
    latest_seen = user_sessions[0].last_seen_at
    if not user.is_active:
        return [], latest_seen
    stored = dict(
        Session.objects.filter(
            session_key__in=[item.session_key for item in user_sessions],
            expire_date__gt=now,
        ).values_list("session_key", "session_data")
    )
    store = SessionStore()
    now_ts = now.timestamp()
    live = [
        OpenSession(device=device_kind(item.user_agent), last_seen_at=item.last_seen_at)
        for item in user_sessions
        if (raw := stored.get(item.session_key)) is not None
        and expiry_reason(store.decode(raw), now_ts) is None
    ]
    return live, latest_seen


def _forecast_mails(
    memberships: Sequence[Membership],
    verified_emails: Sequence[str],
    now: datetime,
    *,
    current_tenant_id: int,
) -> list[MemberForecastMail]:
    keys = recipient_keys(verified_emails)
    live_tenants = [m.tenant_id for m in memberships if m.tenant.deleted_at is None]
    if not keys or not live_tenants:
        return []
    schedules = list(
        ReminderSchedule.objects.filter(
            active_region("region__"), region__tenant_id__in=live_tenants
        ).select_related("region", "region__tenant")
    )
    if not schedules:
        return []
    plants = dict(
        Plant.objects.filter(region_id__in=[s.region_id for s in schedules]).values_list(
            "region_id", "name"
        )
    )
    explicit = explicit_recipients(s.pk for s in schedules)
    members_by_tenant = workspaces(live_tenants)
    notifiable = notifiable_regions((s.region_id for s in schedules), now)
    limit = recipient_limit()
    rows: list[tuple[bool, MemberForecastMail]] = []
    for schedule in schedules:
        typed = explicit.get(schedule.pk, [])
        members = members_by_tenant[schedule.region.tenant_id]
        include = schedule.include_workspace_members
        unstopped = recipient_keys(effective(include, typed, members, stopped=()))
        active_addresses = effective(include, typed, members, stopped=schedule.stopped_recipients)
        active_keys = recipient_keys(active_addresses)
        receives = bool(keys & active_keys)
        stopped = bool(keys & unstopped & set(schedule.stopped_recipients))
        if not receives and not stopped:
            continue
        if not receives:
            status = ForecastMailStatus.STOPPED
        else:
            read = reads_people(include, schedule.hide_recipients, typed)
            state = reminder_state(
                schedule,
                now,
                notifiable=schedule.region_id in notifiable,
                refusal=list_refusal(
                    Resolved(typed, members if read else NO_MEMBERS, active_addresses), limit
                ),
            )
            status = (
                ForecastMailStatus.ON
                if state == ReminderState.SENDING
                else ForecastMailStatus.PAUSED
            )
        rows.append(
            (
                schedule.region.tenant_id != current_tenant_id,
                MemberForecastMail(
                    region_id=schedule.region_id,
                    plant_name=plants.get(schedule.region_id, schedule.region.name),
                    workspace_name=schedule.region.tenant.name,
                    status=status,
                    status_label=FORECAST_MAIL_LABELS[status],
                ),
            )
        )
    return [
        row
        for _, row in sorted(
            rows,
            key=lambda item: (
                item[0],
                item[1].workspace_name.casefold(),
                item[1].plant_name.casefold(),
                item[1].region_id,
            ),
        )
    ]


def _addresses(user: User, verified_emails: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    found: list[str] = []
    for address in (user.email, *verified_emails):
        if address and (folded := address.casefold()) not in seen:
            seen.add(folded)
            found.append(address)
    return found


def member_context(membership: Membership) -> dict[str, Any]:
    user = membership.user
    tenant = membership.tenant
    now = timezone.now()
    all_memberships = sorted(
        Membership.objects.filter(user=user).select_related("tenant"),
        key=lambda row: (row.tenant_id != tenant.pk, row.tenant.name.casefold(), row.pk),
    )
    verified_emails = list(
        EmailAddress.objects.filter(user=user, verified=True)
        .order_by("-primary", "pk")
        .values_list("email", flat=True)
    )
    sessions, latest_session_at = _open_sessions(user, now)
    return {
        "tenant": tenant,
        "member": user,
        "label": member_label(user),
        "is_administrator": membership.role == WorkspaceRole.ADMIN,
        "addresses": _addresses(user, verified_emails),
        "last_used_at": effective_last_use(user, latest_session_at),
        "last_login": user.last_login,
        "date_joined": user.date_joined,
        "sign_in_methods": _sign_in_methods(user),
        "workspaces": all_memberships,
        "multiple_workspaces": len(all_memberships) > 1,
        "sessions": sessions,
        "forecast_mails": _forecast_mails(
            all_memberships, verified_emails, now, current_tenant_id=tenant.pk
        ),
    }
