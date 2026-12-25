import time
from threading import Event

import pytest
from allauth.account.internal.flows.email_verification_by_code import EmailVerificationProcess
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import Membership
from pyracast.erasure import erase_account, is_erased
from pyracast.mail.errors import NotSentError
from pyracast.notifications import jobs, views
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import ReminderSchedule
from pyracast.regions.models import AuditAction, AuditEvent
from tests.support.api import verified_admin
from tests.support.auth_lifecycle import AUTH, PASSWORD, mailed_code, submit
from tests.support.concurrency import behind_open_transaction, paused_in
from tests.support.domain import NOW, make_system
from tests.support.notification_groups import member, second_workspace
from tests.support.notification_transmission import replying, transmit_forecast
from tests.support.notifications import (
    LOCAL_MAIL,
    delivery_envelope,
    member_set,
    pending_address_change,
    queue_forecast_slot,
    save_forecast_schedule,
    ties,
)
from tests.support.social_accounts import PROVIDERS, begin, complete, serve_provider_profile

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

OLD = "login@example.com"
NEW = "new@example.com"
OUTSIDE = "forecast@example.org"
SECOND = "secondary@example.com"


def events(schedule: ReminderSchedule) -> list[tuple[int, int]]:
    return list(
        AuditEvent.objects.filter(
            region_id=schedule.region_id, action=AuditAction.REMINDER_SCHEDULE_UPDATED
        )
        .order_by("pk")
        .values_list("actor_id", "details__schedule_revision")
    )


def addresses(schedule: ReminderSchedule) -> list[str]:
    return list(schedule.recipient_rows.order_by("pk").values_list("address", flat=True))


def snapshot(schedule: ReminderSchedule) -> tuple[object, ...]:
    schedule.refresh_from_db()
    return (
        schedule.revision,
        list(
            schedule.recipient_rows.order_by("pk").values_list("pk", "key", "role", "role_members")
        ),
        ties(schedule),
        events(schedule),
    )


def sign_in(user: User) -> Client:
    user.set_password(PASSWORD)
    user.save(update_fields=["password"])
    client = Client(enforce_csrf_checks=True)
    result = submit(client, "auth/login", {"email": user.email, "password": PASSWORD})
    assert result.status_code == 200, result.content
    assert submit(client, "auth/reauthenticate", {"password": PASSWORD}).status_code == 200
    return client


def begin_change(client: Client, address: str) -> str:
    assert submit(client, "account/email", {"email": address}).status_code == 200
    return mailed_code()


def remove_email(client: Client, address: str) -> int:
    token = client.get("/api/session/").json()["csrf_token"]
    return client.delete(
        AUTH + "account/email",
        {"email": address},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    ).status_code


@pytest.mark.parametrize(
    ("action", "status", "error"),
    [
        ("wrong", 400, "incorrect_code"),
        ("taken", 400, "email_taken"),
        ("expired", 409, None),
        ("replaced", 400, "incorrect_code"),
        ("cancelled", 409, None),
        ("deactivated", 409, None),
        ("same-key", 400, "duplicate_email"),
    ],
)
@override_settings(MAILERS=LOCAL_MAIL)
def test_unfinished_email_changes_preserve_lists_and_envelopes(
    action: str, status: int, error: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = make_system(approved=True)
    foreign = second_workspace(system)
    user = member(system, OLD)
    schedules = [save_forecast_schedule(plant, [OLD, NEW, OUTSIDE]) for plant in (system, foreign)]
    history = [queue_forecast_slot(schedule, 0) for schedule in schedules]
    for delivery in history:
        transmit_forecast(delivery, ([], [], [OLD, NEW, OUTSIDE]))
    deliveries = [*history, *(queue_forecast_slot(schedule, 1) for schedule in schedules)]
    previous = [snapshot(schedule) for schedule in schedules]
    envelopes = [delivery_envelope(delivery) for delivery in deliveries]
    identity = list(EmailAddress.objects.filter(user=user).values_list("pk", "email", "verified"))
    client = sign_in(user)
    if action == "same-key":
        response = submit(client, "account/email", {"email": OLD.upper()})
    else:
        code = begin_change(client, NEW)
        if action == "wrong":
            code = "B" + code[1:] if code[0] == "A" else "A" + code[1:]
        elif action == "taken":
            member(foreign, NEW)
        elif action == "expired":
            later = time.time() + 601
            monkeypatch.setattr(time, "time", lambda: later)
        elif action == "replaced":
            next_code = begin_change(client, SECOND)
            assert next_code != code
        elif action == "cancelled":
            assert remove_email(client, NEW) == 200
        elif action == "deactivated":
            User.objects.filter(pk=user.pk).update(is_active=False)
        response = submit(client, "auth/email/verify", {"key": code})

    assert response.status_code == status, response.content
    if error:
        assert [entry["code"] for entry in response.json()["errors"]] == [error]
    user.refresh_from_db()
    assert user.email == OLD
    assert (
        list(EmailAddress.objects.filter(user=user).values_list("pk", "email", "verified"))
        == identity
    )
    assert [snapshot(schedule) for schedule in schedules] == previous
    assert [delivery_envelope(delivery) for delivery in deliveries] == envelopes


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "unverified"])
@override_settings(MAILERS=LOCAL_MAIL)
def test_deleting_a_secondary_keeps_its_forecast_destination(verified: bool) -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    secondary = EmailAddress.objects.create(user=user, email=SECOND, verified=verified)
    schedule = save_forecast_schedule(system, [OLD, SECOND, OUTSIDE])
    delivery = queue_forecast_slot(schedule, 0)
    state, frozen = snapshot(schedule), delivery_envelope(delivery)

    assert remove_email(sign_in(user), SECOND) == 200

    assert not EmailAddress.objects.filter(pk=secondary.pk).exists()
    assert EmailAddress.objects.get(user=user, primary=True).email == OLD
    assert snapshot(schedule) == state
    assert delivery_envelope(delivery) == frozen
    transmit_forecast(delivery, ([], [], [OLD, SECOND, OUTSIDE]))


@override_settings(MAILERS=LOCAL_MAIL, SOCIALACCOUNT_PROVIDERS=PROVIDERS)
def test_first_verification_leaves_the_forecast_address_as_it_was_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = serve_provider_profile(monkeypatch)
    system = make_system(approved=True)
    user = member(system, OLD, verified=False)
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE])
    delivery = queue_forecast_slot(schedule, 0)
    state, frozen = snapshot(schedule), delivery_envelope(delivery)
    SocialAccount.objects.create(user=user, provider="google", uid=profile["sub"])
    client = Client(enforce_csrf_checks=True)
    assert complete(client, begin(client)).status_code == 401

    response = submit(client, "auth/email/verify", {"key": mailed_code()})

    assert response.status_code == 200, response.content
    assert EmailAddress.objects.get(user=user, primary=True).verified
    assert snapshot(schedule) == state
    assert delivery_envelope(delivery) == frozen


@override_settings(MAILERS=LOCAL_MAIL, ACCOUNT_CHANGE_EMAIL=False)
def test_verifying_a_second_address_keeps_the_primary_forecast_destination() -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE])
    delivery = queue_forecast_slot(schedule, 0)
    state, frozen = snapshot(schedule), delivery_envelope(delivery)
    client = sign_in(user)
    code = begin_change(client, NEW)

    response = submit(client, "auth/email/verify", {"key": code})

    assert response.status_code == 200, response.content
    assert EmailAddress.objects.get(user=user, primary=True).email == OLD
    assert EmailAddress.objects.get(user=user, email=NEW).verified
    assert snapshot(schedule) == state
    assert delivery_envelope(delivery) == frozen


@pytest.mark.parametrize(
    ("primary", "login", "retained"),
    [
        pytest.param(NEW, NEW, OLD.upper(), id="retained-old-key"),
        pytest.param("ops!team@example.com", "ops!team@example.com", None, id="non-plain-primary"),
        pytest.param(NEW, SECOND, None, id="unbacked-login"),
        pytest.param(OLD.upper(), OLD.upper(), None, id="same-folded-primary"),
    ],
)
def test_forecast_changes_require_a_persisted_replacement_of_the_previous_key(
    primary: str, login: str, retained: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE])
    delivery = queue_forecast_slot(schedule, 0)
    state, frozen = snapshot(schedule), delivery_envelope(delivery)
    confirm = pending_address_change(user, NEW)
    finish = EmailVerificationProcess.finish

    def finish_with_legacy_identity(process: EmailVerificationProcess) -> EmailAddress:
        confirmed = finish(process)
        assert confirmed is not None
        EmailAddress.objects.filter(pk=confirmed.pk).update(email=primary)
        User.objects.filter(pk=confirmed.user_id).update(email=login)
        if retained is not None:
            EmailAddress.objects.create(user_id=confirmed.user_id, email=retained)
        return confirmed

    monkeypatch.setattr(EmailVerificationProcess, "finish", finish_with_legacy_identity)
    confirm()

    user.refresh_from_db()
    assert user.email == login
    assert list(
        EmailAddress.objects.filter(user=user)
        .order_by("-primary")
        .values_list("email", "primary", "verified")
    ) == [(primary, True, True), *([] if retained is None else [(retained, False, False)])]
    assert addresses(schedule) == [OLD, OUTSIDE]
    assert snapshot(schedule) == state
    assert delivery_envelope(delivery) == frozen


def test_confirmation_with_a_blank_stored_primary_keeps_the_verified_login_on_the_list() -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    EmailAddress.objects.filter(user=user, email=OLD).update(primary=False)
    EmailAddress.objects.create(user=user, email="", primary=True, verified=True)
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE])
    delivery = queue_forecast_slot(schedule, 0)
    before = snapshot(schedule), delivery_envelope(delivery)

    pending_address_change(user, NEW)()

    user.refresh_from_db()
    assert user.email == NEW
    assert EmailAddress.objects.get(user=user, primary=True, verified=True).email == NEW
    assert addresses(schedule) == [OLD, OUTSIDE]
    assert (snapshot(schedule), delivery_envelope(delivery)) == before


def test_confirmation_leaves_a_frozen_key_without_a_current_typed_or_member_source() -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE], include=True)
    delivery = queue_forecast_slot(schedule, 0)
    frozen = delivery_envelope(delivery)
    assert [row[1] for row in frozen] == [OLD, OUTSIDE]
    schedule = save_forecast_schedule(system, [OUTSIDE], include=True)
    EmailAddress.objects.create(user=user, email=SECOND, verified=True)
    User.objects.filter(pk=user.pk).update(email=SECOND)
    user.refresh_from_db()
    assert EmailAddress.objects.get(user=user, primary=True).email == OLD
    state = snapshot(schedule)

    pending_address_change(user, NEW)()

    user.refresh_from_db()
    assert user.email == NEW
    assert snapshot(schedule) == state
    assert delivery_envelope(delivery) == frozen
    transmit_forecast(delivery, ([], [], [OUTSIDE]))
    transmit_forecast(queue_forecast_slot(schedule, 1), ([], [], [OUTSIDE, NEW]))


@pytest.mark.parametrize(
    "enqueue_first", [True, False], ids=["enqueue-first", "confirmation-first"]
)
def test_enqueue_and_confirmation_resolve_one_committed_recipient_list(enqueue_first: bool) -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE])
    confirm = pending_address_change(user, NEW)

    if enqueue_first:
        delivery, _ = behind_open_transaction(lambda: queue_forecast_slot(schedule, 0), confirm)
    else:
        _, delivery = behind_open_transaction(confirm, lambda: queue_forecast_slot(schedule, 0))

    expected = [OUTSIDE] if enqueue_first else [NEW, OUTSIDE]
    assert [row[1] for row in delivery_envelope(delivery)] == expected
    transmit_forecast(delivery, ([], [], expected))
    transmit_forecast(queue_forecast_slot(schedule, 1), ([], [], [NEW, OUTSIDE]))


@pytest.mark.parametrize(
    "preview_first", [True, False], ids=["preview-first", "confirmation-first"]
)
def test_a_first_preview_serializes_with_confirmation_without_creating_a_schedule(
    preview_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    confirm = pending_address_change(user, NEW)
    administrator = Client()
    administrator.force_login(system.member)
    endpoint = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/preview/"
    body = {
        "enabled": False,
        "include_workspace_members": True,
        "hide_recipients": True,
        "language": "en",
        "recipients": [OUTSIDE],
        "expected_revision": 0,
        "expected_member_set": member_set(system.tenant.pk),
    }

    def preview() -> int:
        response = administrator.post(endpoint, body, content_type="application/json")
        return response.status_code

    if preview_first:
        status, _ = paused_in(
            monkeypatch,
            views,
            "configure_reminders",
            preview,
            confirm,
            after=True,
            require_blocking=True,
        )
    else:
        _, status = behind_open_transaction(confirm, preview)

    assert status == 200
    assert not ReminderSchedule.objects.filter(region=system.region).exists()
    assert not AuditEvent.objects.filter(
        region=system.region, action=AuditAction.REMINDER_SCHEDULE_UPDATED
    ).exists()
    user.refresh_from_db()
    assert user.email == NEW


def test_a_marker_that_commits_first_keeps_its_headers_and_withdraws_the_retry_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    user = member(system, OLD)
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE])
    delivery = queue_forecast_slot(schedule, 0)
    confirm = pending_address_change(user, NEW)
    committed = Event()
    observed: list[list[str]] = []

    def finish_confirmation() -> None:
        confirm()
        committed.set()

    def refuse(message: EmailMessage) -> None:
        assert committed.wait(timeout=10)
        observed.append(list(message.bcc))
        raise NotSentError

    with replying(refuse):
        accepted, _ = paused_in(
            monkeypatch,
            jobs,
            "record_roles",
            lambda: process_notification(delivery.pk, delivery.scheduled_for),
            finish_confirmation,
            after=True,
        )

    assert not accepted
    assert observed == [[OLD, OUTSIDE]]
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.transmit_started_at is not None
    assert [(row[1], row[2], row[3]) for row in delivery_envelope(delivery)] == [
        (OLD, "bcc", True),
        (OUTSIDE, "bcc", False),
    ]


@pytest.mark.parametrize("entry", ["api", "console", "erasure"])
@pytest.mark.parametrize(
    "departure_first", [True, False], ids=["departure-first", "confirmation-first"]
)
@override_settings(MAILERS=LOCAL_MAIL)
def test_departure_and_confirmation_respect_the_membership_at_commit(
    entry: str, departure_first: bool
) -> None:
    system = make_system(approved=True)
    foreign = second_workspace(system)
    user = member(system, "first-login@example.com")
    schedule = save_forecast_schedule(system, [OLD, OUTSIDE])
    outside = save_forecast_schedule(foreign, [OLD, OUTSIDE])
    pending_address_change(user, OLD)()
    user.refresh_from_db()
    client = sign_in(user)
    code = begin_change(client, NEW)
    member(foreign, OLD.upper(), active=False)
    assert ties(schedule) == ties(outside) == {}
    frozen, outside_frozen = queue_forecast_slot(schedule, 0), queue_forecast_slot(outside, 0)
    before = snapshot(outside), delivery_envelope(outside_frozen)
    console, _ = verified_admin() if entry == "console" else (None, None)
    administrator = Client()
    administrator.force_login(system.member)

    def depart() -> None:
        if entry == "api":
            endpoint = f"/api/tenants/{system.tenant.pk}/members/{user.pk}/"
            assert administrator.delete(endpoint).status_code == 204
        elif entry == "console":
            assert console is not None
            path = reverse("admin:workspace_member_removal", args=(system.tenant.pk, user.pk))
            assert console.post(path).status_code == 302
        else:
            erase_account(user.pk, execute=True)

    def confirm() -> tuple[int, str | None]:
        response = submit(client, "auth/email/verify", {"key": code})
        return response.status_code, response.json().get("code")

    if departure_first:
        _, confirmation = behind_open_transaction(depart, confirm)
    else:
        confirmation, _ = behind_open_transaction(confirm, depart)

    if departure_first and entry == "erasure":
        assert confirmation == (400, "session_ended")
    else:
        assert confirmation == (200, None)
    assert not Membership.objects.filter(tenant=system.tenant, user=user).exists()
    user.refresh_from_db()
    if entry == "erasure":
        assert is_erased(user)
    else:
        assert user.email == NEW
    schedule.refresh_from_db()
    expected = [OLD, OUTSIDE] if departure_first else [OUTSIDE]
    assert addresses(schedule) == expected
    assert schedule.revision == (1 if departure_first else 3)
    assert events(schedule) == [
        (system.member.pk, 1),
        *([] if departure_first else [(user.pk, 2)]),
    ]
    assert (snapshot(outside), delivery_envelope(outside_frozen)) == before
    transmit_forecast(frozen, ([], [], expected))
    transmit_forecast(queue_forecast_slot(schedule, 1), ([], [], expected))
    transmit_forecast(outside_frozen, ([], [], [OLD, OUTSIDE]))
    transmit_forecast(queue_forecast_slot(outside, 1), ([], [], [OLD, OUTSIDE]))


def test_overlapping_confirmations_update_a_paused_plant_in_the_trash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    first = make_system(approved=True)
    second = second_workspace(first)
    user = member(first, OLD)
    other = member(second, SECOND)
    Membership.objects.create(tenant=second.tenant, user=user)
    Membership.objects.create(tenant=first.tenant, user=other)
    schedules = [
        save_forecast_schedule(first, [OLD, SECOND, OUTSIDE]),
        save_forecast_schedule(second, [OLD, SECOND], enabled=False),
    ]
    administrator = Client()
    administrator.force_login(second.member)
    location = f"/api/tenants/{second.tenant.pk}/regions/{second.region.pk}/"
    assert administrator.delete(location).status_code == 204
    second_new = "other-new@example.com"
    confirm_first = pending_address_change(user, NEW)
    confirm_second = pending_address_change(other, second_new)

    behind_open_transaction(confirm_first, confirm_second)

    assert [addresses(schedule) for schedule in schedules] == [
        [NEW, second_new, OUTSIDE],
        [NEW, second_new],
    ]
    for plant, schedule in zip((first, second), schedules, strict=True):
        schedule.refresh_from_db()
        assert schedule.revision == 3
        assert schedule.configured_by_id == plant.member.pk
        assert events(schedule) == [(plant.member.pk, 1), (user.pk, 2), (other.pk, 3)]
    assert (
        administrator.post(location + "restore/", {}, content_type="application/json").status_code
        == 200
    )
    restored = administrator.get(location + "reminders/").json()
    assert restored["addresses"]["recipients"] == [NEW, second_new]
    assert restored["enabled"] is False
# Run once beside this change.
