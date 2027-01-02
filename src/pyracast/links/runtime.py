from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID

import httpx
from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from dramatiq import Actor

from pyracast import provider_retry
from pyracast.accounts.models import Tenant, active_workspace
from pyracast.background import lease
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import (
    ACTORS,
    DISPATCH_RESERVATION,
    LAST_REQUEST_START,
    PUBLISH_BATCH,
)
from pyracast.encryption import secret_cipher
from pyracast.links.accounts import active_grants
from pyracast.links.connections import code_expired
from pyracast.links.contract import Reader, RefusalError, reader
from pyracast.links.discovery import append_page, clear_stations, expire_stations, stations
from pyracast.links.hours import advance_equipment
from pyracast.links.installers import process_installer_links
from pyracast.links.models import Device, SourceAccount, SourceGrant, State
from pyracast.links.overview import record_poll
from pyracast.links.schedule import DAY, ZONE, Task, budget, plan, route
from pyracast.links.storage import Answer, store
from pyracast.outbound import TIMEOUT

ACTOR = "collect_plant_links"
BLOCK = {"login_refused", "unknown_account", "blocked", "expired_account", "owner_disabled"}


# The collector cannot change the workspace, portal address, login name or setup choices.
COLLECTION_FIELDS = (
    "phase",
    "revision",
    "next_attempt",
    "accepted_at",
    "failure",
    "lost_at",
    "discovery",
    "discard_at",
    "page",
    "secret",
    "candidate",
    "session",
    "expires_at",
    "renewing",
    "pace",
    "status",
    "refusal",
    "attempts",
    "lease_token",
    "lease_expires_at",
    "due_at",
    "dispatched_at",
    "last_success",
)


def _grants(pk: int) -> QuerySet[SourceGrant]:
    return active_grants().filter(account_id=pk, refusal__in=("", "pending"))


def _due(now: datetime) -> Q:
    return Q(due_at__lte=now, status=State.READY) | lease.claimable(State.RUNNING, now)


def dispatch(actor: Actor[[int], None], now: datetime) -> int:
    if not settings.PYRACAST_PLANT_LINKS:
        return 0
    expire_stations(now)
    advance_equipment(now, PUBLISH_BATCH)
    process_installer_links(now, PUBLISH_BATCH)
    due = SourceAccount.objects.filter(
        _due(now), Q(dispatched_at=None) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION)
    )
    with transaction.atomic():
        ids = list(
            due.select_for_update(skip_locked=True)
            .order_by("due_at", "pk")
            .values_list("pk", flat=True)[:PUBLISH_BATCH]
        )
        SourceAccount.objects.filter(pk__in=ids).update(dispatched_at=now)
    for index, pk in enumerate(ids):
        try:
            actor.send(pk)
        except Exception:
            SourceAccount.objects.filter(pk__in=ids[index:], dispatched_at=now).update(
                dispatched_at=None
            )
            raise
    return len(ids)


@transaction.atomic
def _claim(pk: int) -> UUID | None:
    now = timezone.now()
    account = (
        SourceAccount.objects.select_for_update(skip_locked=True).filter(_due(now), pk=pk).first()
    )
    if account is None:
        return None
    if account.refusal == "login_pending":
        if account.failure == "login_uncertain":
            _block(account, "login_abandoned")
        else:
            lease.release(account)
            account.status = State.READY
            account.failure = account.refusal = "login_uncertain"
            account.next_attempt = account.due_at = now + timedelta(minutes=30)
            account.dispatched_at = None
        account.save(update_fields=COLLECTION_FIELDS)
        return None
    token = lease.take(account, State.RUNNING, now, ACTORS[ACTOR].lease)
    account.dispatched_at = None
    account.save(update_fields=COLLECTION_FIELDS)
    return token


def _block(account: SourceAccount, reason: str) -> None:
    account.next_attempt = None
    account.failure = reason
    if reason in BLOCK:
        account.lost_at = account.lost_at or timezone.now()
    account.status = State.BLOCKED
    account.refusal = reason
    account.session = b""
    lease.release(account)


def _pace(account: SourceAccount, task: Task, reason: str, now: datetime) -> None:
    endpoint = route(task)
    previous = account.pace.get(endpoint, {})
    delay = previous.get("delay", 0)
    learned = previous.get("learned", 0)
    if reason in {"busy", "throttle"}:
        delay = min(3600, max(600 if reason == "throttle" else 120, 2 * delay))
        learned = now.timestamp()
    elif not reason and now.timestamp() - learned >= 86400:
        delay //= 2
        learned = now.timestamp()
    wait = max(delay, 0 if endpoint == "live" else 60)
    if reason:
        wait = max(wait, 300) + provider_retry.draw_jitter_seconds()
    until = now + timedelta(seconds=wait)
    if reason in {"daily_cap", "permission", "parameters", "window", "batch_size", "too_old"}:
        until = now.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0) + DAY
    if reason == "daily_cap":
        previous["cap"] = max(1, previous["used"] - 1)
    account.pace[endpoint] = previous | {
        "until": until.timestamp(),
        "delay": delay,
        "learned": learned,
        "reason": reason,
    }


def _login_failed(account: SourceAccount, reason: str, now: datetime) -> None:
    account.failure = reason
    login = account.pace["login"]
    if reason in {"busy", "throttle", "unavailable", "daily_cap"}:
        delay = min(86400, max(1800, 2 * login.get("delay", 0)))
        account.next_attempt = now + timedelta(seconds=delay)
        login.update(delay=delay, until=account.next_attempt.timestamp())
        account.refusal = reason
    elif account.candidate and not account.workspace_id:
        account.candidate = b""
        SourceGrant.objects.filter(account=account, refusal="pending", revoked_at=None).update(
            refusal=reason
        )
        account.refusal = "candidate_refused"
        if login.get("blocked"):
            _block(account, reason)
    else:
        _block(account, reason)


def _isolate(task: Task) -> None:
    if len(task.grants) == 1:
        grant = task.grants[0]
        grant.progress["denied_endpoint"] = route(task)
        grant.denied_at = grant.denied_at or timezone.now()
        grant.refusal = "owner_disabled"
        grant.save(update_fields=["refusal", "denied_at", "progress"])
        return
    middle = len(task.grants) // 2
    for part in (task.grants[:middle], task.grants[middle:]):
        for grant in part:
            grant.progress["probe_" + task.endpoint] = str(part[0].pk)
    SourceGrant.objects.bulk_update(task.grants, ["progress"])


def _failure(account: SourceAccount, task: Task, reason: str, now: datetime) -> None:
    if account.refusal == "login_pending":
        _login_failed(account, reason, now)
    elif reason == "expired" and not account.renewing:
        account.renewing = True
        account.session = b""
    elif (
        task.endpoint == "stations"
        and SourceGrant.objects.filter(account=account, revoked_at=None).exists()
    ):
        clear_stations(account)
        account.phase = "active"
        account.renewing = False
        account.failure = "listing_failed"
        account.revision += 1
        _pace(account, task, reason, now)
    elif task.endpoint == "stations" and reason not in BLOCK | {"expired"}:
        account.failure = reason
        if reason in {"busy", "throttle", "unavailable", "daily_cap"}:
            _pace(account, task, reason, now)
            account.next_attempt = datetime.fromtimestamp(account.pace["stations"]["until"], UTC)
        else:
            _block(account, reason)
    elif reason == "owner_disabled" and task.grants:
        _isolate(task)
        _pace(account, task, "", now)
    elif reason in BLOCK:
        _block(account, reason)
    elif reason == "expired":
        _block(account, "session_lost")
    else:
        if reason == "unsupported":
            for device in task.devices:
                device.repair[task.endpoint] = True
            Device.objects.bulk_update(task.devices, ["repair"])
        if reason == "inventory_changed":
            for grant in task.grants:
                grant.progress.pop("inventory", None)
            SourceGrant.objects.bulk_update(task.grants, ["progress"])
        _pace(account, task, reason, now)


def _read(adapter: Reader, task: Task) -> Answer:
    if task.devices:
        kind = task.devices[0].kind
        addresses = [device.external_id for device in task.devices]
        if task.end:
            return adapter.history(kind, addresses, task.start, task.end)
        return adapter.live(kind, addresses)
    codes = [grant.external_id for grant in task.grants]
    if task.endpoint == "inventory":
        return adapter.inventory(codes)
    return adapter.hourly(codes, task.start)


class FencedError(Exception):
    pass


def _scope(account: SourceAccount, task: Task, *, lock: bool) -> None:
    if not task.grants:
        if (
            account.phase != "checking"
            or not account.workspace_id
            or str(account.workspace_id) != task.label
            or not Tenant.objects.filter(active_workspace(), pk=account.workspace_id).exists()
        ):
            raise FencedError
        return
    grants = _grants(account.pk).filter(pk__in=[g.pk for g in task.grants])
    if lock:
        grants = grants.select_for_update(of=("self",)).order_by("pk")
    current = {
        (pk, plant, code): (revision, progress)
        for pk, plant, code, revision, progress in grants.values_list(
            "pk", "plant_id", "external_id", "hour_revision", "progress"
        )
    }
    if current.keys() != {(g.pk, g.plant_id, g.external_id) for g in task.grants}:
        raise FencedError
    if lock:
        # A dispatch may have processed equipment changes while this request was in flight.
        for g in task.grants:
            g.hour_revision, g.progress = current[g.pk, g.plant_id, g.external_id]
    if task.devices:
        devices = Device.objects.filter(
            grant__account=account,
            grant__revoked_at=None,
            grant__refusal="",
            retired_at=None,
            external_id__in=[d.external_id for d in task.devices],
        )
        if lock:
            devices = devices.select_for_update().order_by("pk")
        if len({d.external_id for d in task.devices}) != len(task.devices) or set(
            devices.values_list("id", "grant_id", "external_id", "serial", "kind")
        ) != {(d.pk, d.grant_id, d.external_id, d.serial, d.kind) for d in task.devices}:
            raise FencedError


def _owner(pk: int, token: UUID) -> SourceAccount:
    account = SourceAccount.objects.select_for_update().get(pk=pk)
    if not settings.PYRACAST_PLANT_LINKS or not lease.owns(
        account, token, State.RUNNING, timezone.now()
    ):
        raise FencedError
    return account


def _check_login(before: SourceAccount, current: SourceAccount, now: datetime) -> None:
    if code_expired(current, now) or (before.candidate or before.secret) != (
        current.candidate or current.secret
    ):
        raise FencedError


@transaction.atomic
def _guard(before: SourceAccount, token: UUID, task: Task, deadline: datetime, limit: int) -> None:
    account = _owner(before.pk, token)
    now = timezone.now()
    if now >= deadline:
        raise FencedError
    _scope(account, task, lock=False)
    endpoint = route(task)
    if endpoint == "login":
        _check_login(before, account, now)
        login = account.pace.setdefault("login", {})
        recent = [at for at in login.get("recent", []) if at >= now.timestamp() - 600]
        if len(recent) >= 4 or login.get("until", 0) > now.timestamp():
            raise FencedError
        login["recent"] = [*recent, now.timestamp()]
        account.refusal = "login_pending"
    else:
        state = budget(account.pace.get(endpoint, {}), now, endpoint, limit)
        if state["used"] >= state["limit"]:
            raise FencedError
        state["used"] += 1
        if task.endpoint == "past":
            state["past"] = state["day"]
        if endpoint == "live":
            state["recent"].append(now.timestamp())
        account.pace[endpoint] = state
    account.save(update_fields=["refusal", "pace"])


@sensitive_variables()
def _login(before: SourceAccount, token: UUID, task: Task, adapter: Reader) -> bool:
    cipher = secret_cipher(b"link-secret")
    secret = cipher.decrypt(bytes(before.candidate or before.secret)).decode()
    result = adapter.login(before.username, secret)
    with transaction.atomic():
        account = _owner(before.pk, token)
        _check_login(before, account, timezone.now())
        try:
            _scope(account, task, lock=True)
        except FencedError:
            # Login succeeded, so another grant can safely open a session of its own.
            account.refusal = ""
            if account.candidate:
                _login_failed(account, "grant_changed", timezone.now())
            account.save(update_fields=COLLECTION_FIELDS)
            return False
        if account.candidate:
            account.secret = account.candidate
            account.candidate = b""
            SourceGrant.objects.filter(account=account, revoked_at=None, refusal="pending").update(
                refusal=""
            )
        if result.renewed:
            account.secret = cipher.encrypt(result.renewed.encode())
        account.session = secret_cipher(b"link-session").encrypt(result.token.encode())
        account.accepted_at = timezone.now()
        account.next_attempt = None
        account.failure = ""
        if account.lost_at:
            _grants(account.pk).update(
                repaired_at=account.accepted_at,
                data_since=None,
                last_data_at=None,
                last_poll_at=None,
                missed_since=None,
            )
        account.lost_at = None
        if account.phase == "reconnect":
            account.phase = "active"
            account.revision += 1
        account.expires_at = timezone.now() + timedelta(seconds=result.ttl)
        account.refusal = ""
        account.pace["login"] = {"recent": account.pace["login"]["recent"]}
        account.save(update_fields=COLLECTION_FIELDS)
        return True


@transaction.atomic
def _commit(pk: int, token: UUID, task: Task, answer: Answer, adapter: Reader) -> None:
    account = _owner(pk, token)
    _scope(account, task, lock=True)
    arrived = timezone.now()
    denied = any(grant.denied_at for grant in task.grants)
    if store(task, answer, arrived, adapter) and task.endpoint in {"hourly", "live"}:
        account.last_success = arrived
    if (
        denied
        and not any(grant.denied_at for grant in task.grants)
        and not SourceGrant.objects.filter(
            account=account, revoked_at=None, denied_at__isnull=False
        ).exists()
    ):
        account.revision += 1
    record_poll(task, arrived)
    account.renewing = False
    _pace(account, task, "", arrived)
    account.save(update_fields=COLLECTION_FIELDS)
    _owner(pk, token)


@sensitive_variables()
def _listed(account: SourceAccount, now: datetime) -> None:
    found = stations(account, now)
    active = SourceGrant.objects.filter(account=account, revoked_at=None)
    listed = Q(external_id__in=found)
    changed = list(
        active.filter((listed & Q(missing=True)) | (~listed & Q(missing=False)))
        .select_for_update()
        .order_by("pk")
        .only("missing", "progress")
    )
    for grant in changed:
        grant.missing = not grant.missing
        if grant.missing:
            grant.progress["station_missing_at"] = now.isoformat()
        else:
            grant.progress.pop("station_missing_at", None)
    SourceGrant.objects.bulk_update(changed, ["missing", "progress"])


@sensitive_variables()
def _turn(pk: int, token: UUID, client: httpx.Client, deadline: datetime) -> bool:
    account = SourceAccount.objects.get(pk=pk)
    now = timezone.now()
    grants = list(
        _grants(pk)
        .select_related("plant__region")
        .only(
            "external_id",
            "progress",
            "denied_at",
            "repaired_at",
            "data_since",
            "account_id",
            "plant__region__tenant_id",
            "permission_notice_at",
            "last_data_at",
            "last_poll_at",
            "missed_since",
            "plant__region__timezone",
            "plant__region__latitude",
            "plant__region__longitude",
        )
        .order_by("pk")
    )
    listing = account.phase == "checking"
    if not listing and not grants:
        return False
    auth = ""
    if (
        not account.candidate
        and account.session
        and account.expires_at
        and account.expires_at > now
    ):
        auth = secret_cipher(b"link-session").decrypt(bytes(account.session)).decode()
    task: Task
    adapter = reader(
        account.maker,
        account.host,
        auth,
        client,
        lambda: _guard(account, token, task, deadline, limit),
        allow_loopback=settings.DEBUG,
    )
    limit = 0
    if listing:
        limit = adapter.allowance("stations", 0, {})
        state = budget(account.pace.get("stations", {}), now, "stations", limit)
        if state["used"] >= state["limit"] or state.get("until", 0) > now.timestamp():
            if not grants:
                return False
            listing = False
    if listing:
        task = Task("stations" if auth else "login", (), now, str(account.workspace_id))
    elif account.candidate or account.phase == "reconnect":
        task = Task("login", tuple(grants), now, "")
    else:
        devices = list(Device.objects.filter(grant__in=grants, retired_at=None).order_by("pk"))
        selected = plan(account, grants, devices, now, adapter)
        if not selected:
            with transaction.atomic():
                current = _owner(pk, token)
                if current.revision == account.revision and current.pace != account.pace:
                    current.pace = account.pace
                    current.save(update_fields=["pace"])
            return False
        task = selected if auth else Task("login", selected.grants, now, "")
        limit = account.pace[route(selected)]["limit"]
    try:
        if not auth:
            return _login(account, token, task, adapter)
        if listing:
            answer = adapter.plants(account.page)
            with transaction.atomic():
                current = _owner(pk, token)
                _scope(current, task, lock=True)
                arrived = timezone.now()
                append_page(current, account.page, answer, arrived)
                current.next_attempt = None
                if current.phase == "choose":
                    _listed(current, arrived)
                current.save(update_fields=COLLECTION_FIELDS)
        else:
            _commit(pk, token, task, _read(adapter, task), adapter)
    except RefusalError as error:
        with transaction.atomic():
            before = account
            account = _owner(pk, token)
            if not auth:
                _check_login(before, account, timezone.now())
            _scope(account, task, lock=True)
            _failure(account, task, error.reason, timezone.now())
            account.save(update_fields=COLLECTION_FIELDS)
            return (
                (not listing or account.phase == "active" or error.reason == "expired")
                and account.status == State.RUNNING
                and account.refusal
                not in {
                    "busy",
                    "throttle",
                    "unavailable",
                    "daily_cap",
                }
            )
    return True


def collect(pk: int, *, transport: httpx.BaseTransport | None = None) -> None:
    if not settings.PYRACAST_PLANT_LINKS:
        return
    deadline = timezone.now() + LAST_REQUEST_START
    token = claim_unless_contended(ACTOR, pk, partial(_claim, pk))
    if not token:
        return
    # A lost grant, lease or request window ends this turn. Only the owner can release it.
    with (
        suppress(FencedError, SourceAccount.DoesNotExist),
        httpx.Client(timeout=TIMEOUT, transport=transport, trust_env=False) as client,
    ):
        while _turn(pk, token, client, deadline):
            continue
    with transaction.atomic():
        account = SourceAccount.objects.select_for_update().filter(pk=pk).first()
        if account and lease.owns(account, token, State.RUNNING, timezone.now()):
            lease.release(account)
            account.status = State.READY
            account.due_at = max(
                timezone.now() + timedelta(seconds=30),
                datetime.fromtimestamp(account.pace.get("login", {}).get("until", 0), UTC),
            )
            if account.candidate and account.failure == "login_refused":
                account.status = State.BLOCKED
                account.due_at = None
            if account.phase in {"guide", "choose"} and not _grants(pk).exists():
                account.due_at = None
            account.save(update_fields=COLLECTION_FIELDS)
