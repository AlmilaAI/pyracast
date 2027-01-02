import secrets
from collections import defaultdict
from datetime import UTC, date, datetime
from string import ascii_letters, digits

from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.authorization import Member, authorize_change, own_membership
from pyracast.accounts.models import Membership, OutboundMail, OutboundMailKind, WorkspaceRole
from pyracast.encryption import secret_cipher
from pyracast.errors import DomainError, ErrorCode
from pyracast.links.accounts import resume_login, revoke_grants
from pyracast.links.contract import Row
from pyracast.links.discovery import clear_stations, stations
from pyracast.links.makers.fusionsolar import EU_HOSTS, HOSTS
from pyracast.links.models import InstallerLink, SourceAccount, SourceGrant, State
from pyracast.links.overview import monitored, summaries
from pyracast.links.schedule import ZONE
from pyracast.plants.capacity import in_force, plant_capacity, with_latest_capacity
from pyracast.plants.models import Plant, active_plant, eligible_update_plant

EU = "eu5.fusionsolar.huawei.com"
LOOPBACK = "127.0.0.1:8765"


def _granted(tenant: int) -> QuerySet[SourceGrant]:
    return SourceGrant.objects.filter(plant__region__tenant_id=tenant, revoked_at=None)


def _accounts(tenant: int) -> QuerySet[SourceAccount]:
    return SourceAccount.objects.filter(
        Q(workspace_id=tenant) | Q(pk__in=_granted(tenant).values("account_id")),
        maker="fusionsolar",
    )


def _plants(tenant: int, now: datetime) -> dict[int, Row]:
    plants = Plant.objects.filter(eligible_update_plant(), region__tenant_id=tenant)
    result = {}
    for plant in with_latest_capacity(plants).order_by("name", "pk"):
        _, rows = plant_capacity(plant)
        row = in_force(rows, now.astimezone(ZONE).date())
        if row:
            ac = max(row.inverter_capacity_mw or 0, row.export_limit_mw or 0)
            result[plant.pk] = {
                "id": plant.pk,
                "name": plant.name,
                "capacity_kwp": round(row.dc_capacity_mw * 1000, 6),
                "restricted": (ac or row.dc_capacity_mw) >= 100,
            }
    return result


def _proposal(site: Row, plants: dict[int, Row]) -> int | None:
    def key(name: str) -> str:
        return "".join(c for c in name.casefold().replace("\u0131", "i") if c.isalnum())

    matches = [
        pk
        for pk, p in plants.items()
        if not p["restricted"]
        and key(p["name"]) == key(site["name"])
        and (
            site["capacity_kwp"] is None
            or abs(site["capacity_kwp"] - p["capacity_kwp"]) <= 0.05 * p["capacity_kwp"]
        )
    ]
    return matches[0] if len(matches) == 1 else None


def hosts() -> list[str]:
    return [EU, *sorted(HOSTS - EU_HOSTS), *([LOOPBACK] if settings.DEBUG else [])]


@sensitive_variables()
def credentials(account: SourceAccount) -> Row:
    row: Row = {"username": account.username}
    if (not account.accepted_at or account.candidate) and (
        account.phase == "guide"
        or account.failure == "unavailable"
        or (
            account.status == State.BLOCKED
            and account.failure in {"login_refused", "unknown_account"}
        )
    ):
        row["code"] = (
            secret_cipher(b"link-secret")
            .decrypt(bytes(account.candidate or account.secret))
            .decode()
        )
    return row


def _delivery(link: InstallerLink) -> str:
    return (
        OutboundMail.objects.filter(
            kind=OutboundMailKind.ACCOUNT_CONNECTED, context__subject_id=str(link.pk)
        )
        .exclude(context__told="ready")
        .order_by("-pk")
        .values_list("status", flat=True)
        .first()
        or ""
    )


@sensitive_variables()
def dashboard(tenant: int, pk: int | None) -> Row:
    now = timezone.now()
    accounts = _accounts(tenant).order_by("pk")
    if pk:
        accounts = accounts.filter(pk=pk)
    grants = monitored(
        _granted(tenant)
        .filter(active_plant("plant__"), account__in=accounts)
        .select_related("plant__region", "account")
        .defer("account__secret", "account__candidate", "account__session", "account__discovery"),
        now,
    )
    states = summaries(grants, now)
    issues = {
        (
            g.account_id,
            g.plant.region_id,
            g.missed_since if states[g.pk]["state"] == "silent" else None,
        )
        for g in grants
        if states[g.pk]["state"] in {"silent", "denied"}
    }
    denied = {g.account_id for g in grants if g.denied_at and g.refusal == "owner_disabled"}
    by_account: dict[int, list[Row]] = defaultdict(list)
    for g in grants:
        by_account[g.account_id].append(
            {
                "plant": g.plant_id,
                "site": g.plant.region_id,
                "name": g.plant.name,
                "code": g.external_id,
                "missing": g.missing,
                "station": g.station_name or g.external_id,
                "link": states[g.pk],
            }
        )
    plants = _plants(tenant, now)
    invitations = {
        link.account_id: link
        for link in InstallerLink.objects.filter(
            account_id__in=accounts,
            expires_at__gt=now,
            membership_id__in=Membership.objects.filter(
                tenant_id=tenant, role=WorkspaceRole.ADMIN, user__is_active=True
            ),
        )
    }
    rows = []
    for account in accounts:
        if pk and account.workspace_id == tenant and code_expired(account, now):
            account = expire_code(account.pk, now)

        owned = account.workspace_id == tenant
        row: Row = {
            "id": account.pk,
            "phase": account.phase,
            "revision": account.revision,
            "step": account.step,
            "failure": account.failure or ("owner_disabled" if account.pk in denied else ""),
            "deadline": account.deadline,
            "plants": by_account[account.pk],
            "stations": [],
            "owned": owned,
            "next_attempt": account.next_attempt,
        }
        link = invitations.get(account.pk)
        if (
            owned
            and link
            and link.revision == account.revision
            and (not link.site_id or (account.pk, link.site_id, link.inspection_since) in issues)
        ):
            row["installer_site"] = link.site_id
            if not link.inspection_since or not link.submitted_at:
                if pk:
                    row["installer_delivery"] = _delivery(link)
                row["installer_until"] = link.expires_at
        if owned:
            row.update(username=account.username, host=account.host)
        if (
            account.phase in {"checking", "reconnect"}
            and account.status != State.BLOCKED
            and account.failure
            not in {"busy", "unavailable", "throttle", "daily_cap", "login_uncertain"}
        ):
            row["failure"] = ""
        if row["failure"] == "listing_failed" or (
            account.phase == "checking" and not row["failure"]
        ):
            until = account.pace.get("stations", {}).get("until", 0)
            if until > now.timestamp() and account.accepted_at and by_account[account.pk]:
                row["failure"] = "listing_failed"
                row["next_attempt"] = datetime.fromtimestamp(until, UTC)
        if pk and owned:
            if account.phase == "choose":
                row["list_expired"] = account.failure != "no_plants" and (
                    not account.discard_at or account.discard_at <= now
                )
                found = stations(account, now)
                row["stations"] = [
                    {"code": code, **site, "proposal": _proposal(site, plants)}
                    for code, site in found.items()
                ]
            row.update(credentials(account))
        rows.append(row)
    if pk and not rows:
        raise SourceAccount.DoesNotExist
    return {
        "accounts": rows,
        "plants": list(plants.values()),
        "hosts": hosts(),
    }


@sensitive_variables()
def _secret() -> bytes:
    value = "".join(secrets.choice(ascii_letters + digits) for _ in range(20))
    return secret_cipher(b"link-secret").encrypt(("Aa7" + value).encode())


def code_expired(row: SourceAccount, now: datetime) -> bool:
    deadline = row.pace.get("login", {}).get("installer_until")
    return deadline is not None and deadline <= now.timestamp()


def rotate_pending_code(row: SourceAccount) -> None:
    deadline = row.pace.get("login", {}).pop("installer_until", None)
    if deadline is None or (row.accepted_at and not row.candidate):
        return
    row.failure = row.refusal = ""
    row.next_attempt = row.due_at = None
    if row.accepted_at:
        row.candidate = _secret()
        row.failure = row.refusal = "login_refused"
        row.phase = "active"
    else:
        row.secret = _secret()
        row.phase = "guide"
        row.step = 2
        row.lost_at = None
    if row.status != State.RUNNING:
        row.status = State.BLOCKED if row.accepted_at else State.READY


@transaction.atomic
def expire_code(pk: int, now: datetime) -> SourceAccount:
    account = SourceAccount.objects.select_for_update().get(pk=pk)
    if code_expired(account, now):
        rotate_pending_code(account)
        account.revision += 1
        account.save()
    return account


def _start(tenant: int) -> SourceAccount:
    existing = (
        SourceAccount.objects.filter(workspace_id=tenant)
        .exclude(pk__in=_granted(tenant).values("account_id"))
        .first()
    )
    if existing:
        return existing
    return SourceAccount.objects.create(
        workspace_id=tenant,
        maker="fusionsolar",
        host=EU,
        username="pyra" + secrets.token_hex(7),
        secret=_secret(),
        phase="guide",
        due_at=None,
    )


def _choose(
    account: SourceAccount, member: Membership, choices: dict[str, int], now: datetime
) -> None:
    found = stations(account, now)
    plants = _plants(member.tenant_id, now)
    if not set(choices.values()) <= plants.keys():
        raise Plant.DoesNotExist
    if (
        not choices
        or not choices.keys() <= found.keys()
        or any(plants[pk]["restricted"] for pk in choices.values())
    ):
        raise DomainError(ErrorCode.INVALID_REQUEST)
    old = {g.external_id: g for g in _granted(member.tenant_id).filter(account=account)}
    removed = [
        g.pk
        for code, g in old.items()
        if code in found
        and (g.plant_id in plants or code in choices)
        and choices.get(code) != g.plant_id
    ]
    SourceGrant.objects.filter(pk__in=removed).update(
        revoked_at=now, revoked_user_id=member.user_id
    )
    SourceGrant.objects.bulk_create(
        [
            SourceGrant(
                account=account,
                plant_id=pk,
                external_id=code,
                station_name=found[code]["name"],
                granted_at=now,
                granted_by=member,
            )
            for code, pk in choices.items()
            if code not in old or old[code].plant_id != pk
        ]
    )
    clear_stations(account)
    account.phase = "active"


def _remove(account: SourceAccount, member: Membership) -> None:
    grants = _granted(member.tenant_id).filter(account=account)
    if grants.exists():
        revoke_grants(grants, user_id=member.user_id)
    else:
        account.delete()


def _recheck(account: SourceAccount, tenant: int, site: int | None) -> None:
    denied = _granted(tenant).filter(account=account, refusal="owner_disabled")
    if site:
        denied = denied.filter(plant__region_id=site)
    if denied.exists() and not account.lost_at and account.status != State.BLOCKED:
        for grant in denied:
            if grant.progress.get("denied_endpoint") == "inventory":
                grant.progress.pop("inventory", None)
            grant.refusal = ""
            grant.save(update_fields=["progress", "refusal"])
    elif account.failure and account.workspace_id == tenant and account.status == State.BLOCKED:
        resume_login(account)
    else:
        raise DomainError(ErrorCode.INVALID_REQUEST)


def _options(
    row: SourceAccount,
    tenant: int,
    action: str,
    deadline: date | None,
    host: str | None,
    now: datetime,
) -> None:
    if row.status == State.RUNNING and action not in {
        "check",
        "choose",
        "extend",
        "cancel",
        "unlink",
    }:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    if row.workspace_id != tenant and (action != "retry" or deadline or host):
        raise DomainError(ErrorCode.INVALID_REQUEST)
    if host and action not in {"guide", "retry", "check"}:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    if deadline:
        if deadline <= now.astimezone(ZONE).date():
            raise DomainError(ErrorCode.INVALID_REQUEST)
        row.deadline = deadline
    if host:
        if row.accepted_at or (host not in HOSTS and not (settings.DEBUG and host == LOOPBACK)):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        row.host = EU if host in EU_HOSTS else host


def _schedule(
    row: SourceAccount,
    member: Membership,
    action: str,
    previous: str,
    choices: dict[str, int] | None,
    now: datetime,
    repair_site: int | None,
) -> None:
    if (
        action == "check"
        and row.phase in {"guide", "choose", "active"}
        and row.status != State.BLOCKED
        and row.failure != "login_uncertain"
    ):
        clear_stations(row)
        row.phase = "checking"
        row.failure = ""
    elif action == "retry":
        if previous != row.host and row.failure == "unavailable":
            row.pace["login"].pop("until", None)
            row.next_attempt = None
            row.failure = ""
            row.refusal = ""
        else:
            _recheck(row, member.tenant_id, repair_site)
    elif action == "choose" and row.phase == "choose":
        _choose(row, member, choices or {}, now)
    else:
        raise DomainError(ErrorCode.INVALID_REQUEST)


@transaction.atomic
def change(
    access: Member,
    tenant: int,
    action: str,
    *,
    account: int | None = None,
    revision: int | None = None,
    choices: dict[str, int] | None = None,
    station: str | None = None,
    repair_site: int | None = None,
    step: int | None = None,
    deadline: date | None = None,
    host: str | None = None,
) -> int:
    if action == "start":
        authorize_change(access, tenant, role=WorkspaceRole.ADMIN)
        return _start(tenant).pk
    if account is None:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    row = _accounts(tenant).select_for_update().get(pk=account)
    member = own_membership(authorize_change(access, tenant, role=WorkspaceRole.ADMIN))
    if row.revision != revision:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    pk = row.pk
    if action == "remove":
        _remove(row, member)
        return pk
    now = timezone.now()
    if code_expired(row, now):
        raise DomainError(ErrorCode.INVALID_REQUEST)
    previous = row.host
    _options(row, tenant, action, deadline, host, now)
    row.revision += 1
    if action == "guide" and row.phase == "guide" and step:
        row.step = step
    elif action == "extend" and deadline:
        pass
    elif action == "unlink":
        grant = _granted(tenant).filter(account=row, external_id=station, missing=True)
        if not grant.exists():
            raise DomainError(ErrorCode.INVALID_REQUEST)
        revoke_grants(grant, user_id=member.user_id)
        return pk
    elif (
        action == "cancel"
        and row.phase in {"checking", "choose"}
        and _granted(tenant).filter(account=row).exists()
    ):
        clear_stations(row)
        if row.failure == "no_plants":
            row.failure = ""
        row.phase = "active"
    elif (
        action == "replace"
        and row.accepted_at
        and row.failure in {"login_refused", "unknown_account"}
    ):
        if not row.candidate:
            row.candidate = _secret()
    else:
        _schedule(row, member, action, previous, choices, now, repair_site)
        if row.status != State.RUNNING:
            row.due_at = now
            row.dispatched_at = None
            row.status = State.READY
    row.save()
    return pk
