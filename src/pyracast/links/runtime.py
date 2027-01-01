from datetime import datetime, timedelta
from functools import partial
from uuid import UUID
from zoneinfo import ZoneInfo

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
from pyracast.links.schedule import DAY, Task, pending, route
from pyracast.links.storage import Answer, store
from pyracast.outbound import TIMEOUT
from pyracast.plants.models import active_plant
from pyracast.regions.models import approved_at_current_revision
from pyracast.regions.zones import ISTANBUL_ZONE

ACTOR = "collect_plant_links"
BLOCK = {"login_refused", "unknown_account", "blocked", "expired_account", "owner_disabled"}


def _grants(pk: int) -> QuerySet[SourceGrant]:
    return SourceGrant.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        account_id=pk,
        revoked_at=None,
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
        until = (
            now.astimezone(ZoneInfo(ISTANBUL_ZONE)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            + DAY
        )
    account.pace[endpoint] = {
        "until": until.timestamp(),
        "delay": delay,
        "learned": learned,
        "reason": reason,
    }


def _failure(account: SourceAccount, task: Task, reason: str, now: datetime) -> None:
    if account.refusal == "login_pending" or reason in BLOCK:
        _block(account, reason)
    elif reason == "expired":
        if account.renewing:
            _block(account, "session_lost")
        else:
            account.renewing = True
            account.session = b""
    else:
        if reason == "unsupported":
            Device.objects.filter(pk__in=[d.pk for d in task.devices]).update(
                repair={"unsupported": True}
            )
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
    if route(task) == "daily":
        return adapter.daily(codes, task.start)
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
def _guard(pk: int, token: UUID, task: Task, deadline: datetime, *, login: bool) -> None:
    account = _owner(pk, token)
    if timezone.now() >= deadline:
        raise FencedError
    _scope(account, task, lock=False)
    if login:
        account.refusal = "login_pending"
        account.save(update_fields=["refusal"])


@sensitive_variables()
def _turn(pk: int, token: UUID, client: httpx.Client, deadline: datetime) -> bool:
    account = SourceAccount.objects.get(pk=pk)
    now = timezone.now()
    grants = list(_grants(pk).select_related("plant__region").order_by("pk"))
    devices = list(Device.objects.filter(grant__in=grants).order_by("pk"))
    session = secret_cipher(b"link-session")
    auth = (
        session.decrypt(bytes(account.session)).decode()
        if account.session and account.expires_at and account.expires_at > now
        else ""
    )
    task: Task
    adapter = reader(
        account.maker,
        account.host,
        auth,
        client,
        lambda: _guard(pk, token, task, deadline, login=not auth),
    )
    tasks = pending(grants, devices, now, adapter)
    selected = next(
        (t for t in tasks if account.pace.get(route(t), {}).get("until", 0) <= now.timestamp()),
        None,
    )
    if selected is None:
        return False
    task = selected
    try:
        if not auth:
            secret = secret_cipher(b"link-secret").decrypt(bytes(account.secret)).decode()
            auth, ttl = adapter.login(account.username, secret)
            with transaction.atomic():
                account = _owner(pk, token)
                _scope(account, task, lock=True)
                account.session = session.encrypt(auth.encode())
                account.expires_at = now + timedelta(seconds=ttl)
                account.refusal = ""
                account.save()
        answer = _read(adapter, task)
        with transaction.atomic():
            account = _owner(pk, token)
            _scope(account, task, lock=True)
            arrived = timezone.now()
            store(task, answer, arrived, adapter)
            account.renewing = False
            account.last_success = arrived
            _pace(account, task, "", arrived)
            account.save()
            _owner(pk, token)
    except RefusalError as error:
        with transaction.atomic():
            account = _owner(pk, token)
            _scope(account, task, lock=True)
            _failure(account, task, error.reason, timezone.now())
            account.save()
            return account.status == State.RUNNING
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
            account.due_at = timezone.now() + timedelta(seconds=30)
            account.save()
