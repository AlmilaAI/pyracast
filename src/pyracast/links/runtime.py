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
from pyracast.background import lease
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import (
    ACTORS,
    DISPATCH_RESERVATION,
    LAST_REQUEST_START,
    PUBLISH_BATCH,
)
from pyracast.encryption import secret_cipher
from pyracast.links.contract import Reader, RefusalError, reader
from pyracast.links.models import Device, SourceAccount, SourceGrant, State
from pyracast.links.schedule import DAY, ZONE, Task, budget, plan, route
from pyracast.links.storage import Answer, store
from pyracast.outbound import TIMEOUT
from pyracast.plants.models import active_plant
from pyracast.regions.models import approved_at_current_revision

ACTOR = "collect_plant_links"
BLOCK = {"login_refused", "unknown_account", "blocked", "expired_account", "owner_disabled"}


def _grants(pk: int) -> QuerySet[SourceGrant]:
    return SourceGrant.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        account_id=pk,
        revoked_at=None,
        refusal__in=("", "pending"),
        plant__region__tenant__deleted_at=None,
    )


def _due(now: datetime) -> Q:
    return Q(due_at__lte=now, status=State.READY) | lease.claimable(State.RUNNING, now)


def dispatch(actor: Actor[[int], None], now: datetime) -> int:
    if not settings.PYRACAST_PLANT_LINKS:
        return 0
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
        _block(account, "login_uncertain")
        account.save()
        return None
    token = lease.take(account, State.RUNNING, now, ACTORS[ACTOR].lease)
    account.dispatched_at = None
    account.save()
    return token


def _block(account: SourceAccount, reason: str) -> None:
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
    login = account.pace["login"]
    if reason in {"busy", "throttle", "unavailable", "daily_cap"}:
        delay = min(86400, max(1800, 2 * login.get("delay", 0)))
        login.update(delay=delay, until=now.timestamp() + delay)
        account.refusal = reason
    elif account.candidate:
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
        SourceGrant.objects.filter(pk=task.grants[0].pk).update(refusal="owner_disabled")
        return
    middle = len(task.grants) // 2
    for part in (task.grants[:middle], task.grants[middle:]):
        for grant in part:
            grant.progress["probe_" + task.endpoint] = str(part[0].pk)
    SourceGrant.objects.bulk_update(task.grants, ["progress"])


def _failure(account: SourceAccount, task: Task, reason: str, now: datetime) -> None:
    if account.refusal == "login_pending":
        _login_failed(account, reason, now)
    elif reason == "owner_disabled":
        _isolate(task)
        _pace(account, task, "", now)
    elif reason in BLOCK:
        _block(account, reason)
    elif reason == "expired":
        if account.renewing:
            _block(account, "session_lost")
        else:
            account.renewing = True
            account.session = b""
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
    grants = _grants(account.pk).filter(pk__in=[g.pk for g in task.grants])
    if lock:
        grants = grants.select_for_update(of=("self",)).order_by("pk")
    if set(grants.values_list("id", "plant_id", "external_id")) != {
        (g.pk, g.plant_id, g.external_id) for g in task.grants
    }:
        raise FencedError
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


@transaction.atomic
def _guard(pk: int, token: UUID, task: Task, deadline: datetime, limit: int) -> None:
    account = _owner(pk, token)
    now = timezone.now()
    if now >= deadline:
        raise FencedError
    _scope(account, task, lock=False)
    endpoint = route(task)
    if endpoint == "login":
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
def _login(account: SourceAccount, token: UUID, task: Task, adapter: Reader) -> bool:
    cipher = secret_cipher(b"link-secret")
    secret = cipher.decrypt(bytes(account.candidate or account.secret)).decode()
    result = adapter.login(account.username, secret)
    with transaction.atomic():
        account = _owner(account.pk, token)
        try:
            _scope(account, task, lock=True)
        except FencedError:
            # Login succeeded, so another grant can safely open a session of its own.
            account.refusal = ""
            if account.candidate:
                _login_failed(account, "grant_changed", timezone.now())
            account.save()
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
        account.expires_at = timezone.now() + timedelta(seconds=result.ttl)
        account.refusal = ""
        account.pace["login"] = {"recent": account.pace["login"]["recent"]}
        account.save()
        return True


@transaction.atomic
def _commit(pk: int, token: UUID, task: Task, answer: Answer, adapter: Reader) -> None:
    account = _owner(pk, token)
    _scope(account, task, lock=True)
    arrived = timezone.now()
    if store(task, answer, arrived, adapter) and task.endpoint in {"hourly", "live"}:
        account.last_success = arrived
    account.renewing = False
    _pace(account, task, "", arrived)
    account.save()
    _owner(pk, token)


@sensitive_variables()
def _turn(pk: int, token: UUID, client: httpx.Client, deadline: datetime) -> bool:
    account = SourceAccount.objects.get(pk=pk)
    now = timezone.now()
    grants = list(_grants(pk).select_related("plant__region").order_by("pk"))
    if not grants:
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
        account.maker, account.host, auth, client, lambda: _guard(pk, token, task, deadline, limit)
    )
    limit = 0
    if account.candidate:
        task = Task("login", tuple(grants), now, "")
    else:
        devices = list(Device.objects.filter(grant__in=grants, retired_at=None).order_by("pk"))
        selected = plan(account, grants, devices, now, adapter)
        if not selected:
            with transaction.atomic():
                current = _owner(pk, token)
                if current.pace != account.pace:
                    current.pace = account.pace
                    current.save(update_fields=["pace"])
            return False
        task = selected if auth else Task("login", selected.grants, now, "")
        limit = account.pace[route(selected)]["limit"]
    try:
        if not auth:
            return _login(account, token, task, adapter)
        _commit(pk, token, task, _read(adapter, task), adapter)
    except RefusalError as error:
        with transaction.atomic():
            account = _owner(pk, token)
            _scope(account, task, lock=True)
            _failure(account, task, error.reason, timezone.now())
            account.save()
            return account.status == State.RUNNING and account.refusal not in {
                "busy",
                "throttle",
                "unavailable",
                "daily_cap",
            }
    return True


def collect(pk: int, *, transport: httpx.BaseTransport | None = None) -> None:
    if not settings.PYRACAST_PLANT_LINKS:
        return
    deadline = timezone.now() + LAST_REQUEST_START
    token = claim_unless_contended(ACTOR, pk, partial(_claim, pk))
    if not token:
        return
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport, trust_env=False) as client:
            while _turn(pk, token, client, deadline):
                pass
    except FencedError:
        pass
    with transaction.atomic():
        account = SourceAccount.objects.select_for_update().get(pk=pk)
        if lease.owns(account, token, State.RUNNING, timezone.now()):
            lease.release(account)
            account.status = State.READY
            account.due_at = max(
                timezone.now() + timedelta(seconds=30),
                datetime.fromtimestamp(account.pace.get("login", {}).get("until", 0), UTC),
            )
            account.save()
