from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.models import EmailAddress
from django.core.mail import EmailMultiAlternatives
from django.db import connections
from django.test import Client, override_settings

from pyracast.accounts.models import OutboundMail, OutboundMailError, OutboundMailKind
from pyracast.accounts.operations import reassign_workspace_admin
from pyracast.erasure import erase_account
from pyracast.mail.errors import NotSentError
from pyracast.notifications.event_messages import compose_event_mail
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryStatus,
    ReminderState,
)
from pyracast.notifications.operations import recipient_limit, set_recipient_limit
from pyracast.notifications.outbox import send_outbound_mail
from pyracast.notifications.recipients import effective_recipients, workspace
from pyracast.notifications.retention import trim_rendered_mail
from pyracast.outreach.forecast_delivery import first_email_at
from pyracast.outreach.people import eligible_forecast_addresses
from pyracast.platform_admin.firm_mail import plant_mails
from pyracast.platform_admin.recipient_limit import newly_paused
from pyracast.regions.customer_order import mailed_regions
from tests.support.domain import NOW, make_system
from tests.support.notification_groups import member, second_workspace
from tests.support.notification_transmission import replying, transmit_forecast
from tests.support.notifications import queue_forecast_slot, save_forecast_schedule
from tests.support.workspaces import post, signed_in

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

ADDRESS = "recipient@example.com"
OTHER = "other@example.net"
STOP = "/api/forecast-email/stop/"


def forecast(delivery: NotificationDelivery) -> EmailMultiAlternatives:
    with replying(lambda _: None) as sent:
        assert process_notification(delivery.pk, delivery.available_at)
    (message,) = sent
    assert isinstance(message, EmailMultiAlternatives)
    return message


def stop_token(message: EmailMultiAlternatives) -> str:
    url = next(line.split()[-1] for line in message.body.splitlines() if "#token=" in line)
    return parse_qs(urlsplit(url).fragment)["token"][0]


def confirmed_post(client: Client, url: str, data: dict[str, str]) -> int:
    csrf = client.get("/api/session/").json()["csrf_token"]
    return client.post(
        url, data, content_type="application/json", HTTP_X_CSRFTOKEN=csrf
    ).status_code


@override_settings(PYRACAST_SMTP_DKIM_LIST_HEADERS=True)
def test_a_shared_forecast_stops_one_address_once_and_never_retries_it() -> None:
    system = make_system(approved=True)
    email = "administrator@example.com"
    system.member.email = email
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(user=system.member, email=email, primary=True, verified=True)
    recipient = member(system, ADDRESS)
    schedule = save_forecast_schedule(system, [ADDRESS, OTHER])
    another = save_forecast_schedule(second_workspace(system), [ADDRESS])
    message = forecast(queue_forecast_slot(schedule, 0))
    token = stop_token(message)
    assert system.tenant.name in message.body
    assert "/privacy/" in message.body
    assert f"#token={token}" in str(message.alternatives[0][0])
    assert "List-Unsubscribe" not in message.extra_headers

    retry = queue_forecast_slot(schedule, 1)

    def proven_unsent(_: object) -> None:
        raise NotSentError()

    with replying(proven_unsent):
        assert not process_notification(retry.pk, retry.available_at)
    retry.refresh_from_db()
    assert retry.status == NotificationDeliveryStatus.RETRY
    assert retry.prepared_message

    client = Client(enforce_csrf_checks=True)
    body = {"token": token, "address": ADDRESS}
    assert client.get("/api/forecast-email/stop/preview/").status_code == 405
    assert confirmed_post(client, "/api/forecast-email/stop/preview/", {"token": token}) == 200
    assert post(Client(), "/api/forecast-email/stop/preview/", {"token": token}).json() == {
        "needs_address": True
    }
    assert post(client, STOP, body).status_code == 403
    assert set(effective_recipients(schedule)) == {ADDRESS, OTHER}
    assert confirmed_post(client, STOP, {"token": token}) == 400
    assert confirmed_post(client, STOP, {**body, "address": "missing@example.org"}) == 204

    barrier = Barrier(2)

    def press() -> int:
        try:
            caller = Client(enforce_csrf_checks=True)
            barrier.wait(timeout=10)
            return confirmed_post(caller, STOP, body)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        presses = [workers.submit(press) for _ in range(2)]
        assert [press.result(timeout=15) for press in presses] == [204, 204]

    schedule.refresh_from_db()
    assert effective_recipients(schedule) == [OTHER]
    assert effective_recipients(another) == [ADDRESS]
    assert retry.recipient_rows.get(key=ADDRESS).revoked
    notice = OutboundMail.objects.get(kind=OutboundMailKind.FORECAST_RECIPIENT_STOPPED)
    with replying(lambda _: None) as sent:
        assert send_outbound_mail(notice.pk, notice.available_at)
    assert sent[0].to == [email]
    assert ADDRESS not in sent[0].body
    confirmation = OutboundMail.objects.get(kind="forecast_stop_confirmation")
    assert confirmation.recipient == ADDRESS
    with replying(lambda _: None) as sent:
        assert send_outbound_mail(confirmation.pk, confirmation.available_at)
    assert sent[0].to == [ADDRESS]
    assert "administrator" in sent[0].body
    assert "#token=" not in sent[0].body

    settings = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    assert post(signed_in(recipient), settings + "resume/", {"address": ADDRESS}).status_code == 403
    admin = signed_in(system.member)
    assert admin.get(settings).json()["addresses"]["stopped"] == [ADDRESS]
    limit = recipient_limit()
    set_recipient_limit(system.admin, 1, expected=limit)
    refused = post(admin, settings + "resume/", {"address": ADDRESS})
    assert (refused.status_code, refused.json()["code"]) == (400, "recipient_limit_exceeded")
    assert admin.get(settings).json()["addresses"]["stopped"] == [ADDRESS]
    set_recipient_limit(system.admin, limit, expected=1)
    assert post(admin, settings + "resume/", {"address": ADDRESS}).status_code == 204
    schedule.refresh_from_db()
    assert set(effective_recipients(schedule)) == {ADDRESS, OTHER}
    transmit_forecast(retry, ([], [], [OTHER]))
    transmit_forecast(queue_forecast_slot(schedule, 2), ([], [], [ADDRESS, OTHER]))


@pytest.mark.parametrize("dkim", [False, True])
def test_a_sole_recipient_can_stop_forecasts_with_no_account(dkim: bool) -> None:
    system = make_system(approved=True)
    schedule = save_forecast_schedule(system, [ADDRESS])
    assert mailed_regions().filter(pk=system.region.pk).exists()
    with override_settings(PYRACAST_SMTP_DKIM_LIST_HEADERS=dkim):
        message = forecast(queue_forecast_slot(schedule, 0))
    token = stop_token(message)
    client = Client(enforce_csrf_checks=True)
    assert confirmed_post(client, "/api/forecast-email/stop/preview/", {"token": token}) == 200
    assert post(Client(), "/api/forecast-email/stop/preview/", {"token": token}).json() == {
        "needs_address": False
    }
    assert (
        confirmed_post(client, "/api/forecast-email/stop/preview/", {"token": token + "a"}) == 404
    )
    if dkim:
        assert message.extra_headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        parsed = urlsplit(message.extra_headers["List-Unsubscribe"].strip("<>"))
        assert not parsed.query
        url = parsed.path
        assert client.get(url).status_code == 405
        invalid = client.post(url, {"List-Unsubscribe": "wrong"})
        assert (invalid.status_code, invalid.json()["code"]) == (400, "invalid_request")
        assert (
            Client(enforce_csrf_checks=True)
            .post(url, {"List-Unsubscribe": "One-Click"})
            .status_code
            == 204
        )
    else:
        assert "List-Unsubscribe" not in message.extra_headers
        assert confirmed_post(client, STOP, {"token": token}) == 204
    schedule.refresh_from_db()
    assert effective_recipients(schedule) == []
    assert not mailed_regions().filter(pk=system.region.pk).exists()


def test_stopped_addresses_are_excluded_from_console_limits_and_contact_choices() -> None:
    system = make_system(approved=True)
    schedule = save_forecast_schedule(system, [ADDRESS, OTHER])
    token = stop_token(forecast(queue_forecast_slot(schedule, 0)))
    assert confirmed_post(Client(), STOP, {"token": token, "address": ADDRESS}) == 204
    assert eligible_forecast_addresses(system.tenant.pk) == {OTHER}
    assert [row.region_id for row in newly_paused(1, 0)] == [system.region.pk]


def test_a_shared_envelope_still_requires_an_address_after_erasure() -> None:
    system = make_system(approved=True)
    person = member(system, ADDRESS)
    schedule = save_forecast_schedule(system, [ADDRESS, OTHER])
    delivery = queue_forecast_slot(schedule, 0)
    token = stop_token(forecast(delivery))
    erase_account(person.pk, execute=True)
    assert list(delivery.recipient_rows.values_list("address", flat=True)) == [OTHER]
    client = Client()
    preview = post(client, "/api/forecast-email/stop/preview/", {"token": token})
    assert preview.json() == {"needs_address": True}
    assert confirmed_post(client, STOP, {"token": token}) == 400
    schedule.refresh_from_db()
    assert effective_recipients(schedule) == [OTHER]
    delivery.refresh_from_db()
    assert delivery.recipient_count == 2
    assert trim_rendered_mail(delivery.scheduled_for + timedelta(days=91), 10) == 1
    delivery.refresh_from_db()
    assert not delivery.recipient_rows.exists()
    assert delivery.recipient_count == 2


def test_the_current_administrator_is_told_when_the_last_recipient_stops() -> None:
    system = make_system(approved=True)
    email = "old-admin@example.com"
    system.member.email = email
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(user=system.member, email=email, primary=True, verified=True)
    successor = member(system, "new-admin@example.com")
    schedule = save_forecast_schedule(system, [ADDRESS])
    client = Client()
    token = stop_token(forecast(queue_forecast_slot(schedule, 0)))
    assert first_email_at(system.region, NOW) is not None
    assert confirmed_post(client, STOP, {"token": token}) == 204
    reassign_workspace_admin(
        system.admin, system.tenant.pk, successor.pk, expected_admin_id=system.member.pk
    )
    notice = OutboundMail.objects.get(kind=OutboundMailKind.FORECAST_RECIPIENT_STOPPED)
    with replying(lambda _: None) as sent:
        assert send_outbound_mail(notice.pk, notice.available_at)
    assert sent[0].to == [successor.email]
    assert "Nobody receives forecast emails" in sent[0].body
    assert first_email_at(system.region, NOW) is None
    (plant,) = plant_mails(system.tenant, workspace(system.tenant.pk), NOW)
    assert plant.state == ReminderState.NO_RECIPIENTS
    assert plant.summary == "On, but nobody gets it"
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    assert signed_in(successor).get(path).json()["state"] == ReminderState.NO_RECIPIENTS


def test_account_erasure_removes_a_stop_key_that_is_no_longer_listed() -> None:
    system = make_system(approved=True)
    person = member(system, ADDRESS)
    schedule = save_forecast_schedule(system, [], include=True)
    token = stop_token(forecast(queue_forecast_slot(schedule, 0)))
    assert confirmed_post(Client(), STOP, {"token": token}) == 204
    schedule.refresh_from_db()
    assert schedule.stopped_recipients == [ADDRESS]

    erase_account(person.pk, execute=True)

    schedule.refresh_from_db()
    assert schedule.stopped_recipients == []


def test_an_expired_forecast_link_can_no_longer_stop_mail() -> None:
    system = make_system(approved=True)
    schedule = save_forecast_schedule(system, [ADDRESS])
    delivery = queue_forecast_slot(schedule, 0)
    token = stop_token(forecast(delivery))
    assert trim_rendered_mail(delivery.scheduled_for + timedelta(days=91), 10) == 1

    client = Client(enforce_csrf_checks=True)
    assert confirmed_post(client, STOP + "preview/", {"token": token}) == 404
    assert confirmed_post(client, STOP, {"token": token}) == 404
    assert effective_recipients(schedule) == [ADDRESS]


def test_a_stop_notice_is_skipped_if_its_administrator_or_plant_is_gone() -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.trash import trash_region

    system = make_system(approved=True)
    schedule = save_forecast_schedule(system, [ADDRESS])
    token = stop_token(forecast(queue_forecast_slot(schedule, 0)))
    assert confirmed_post(Client(), STOP, {"token": token}) == 204
    notice = OutboundMail.objects.get(kind=OutboundMailKind.FORECAST_RECIPIENT_STOPPED)

    system.member.is_active = False
    system.member.save(update_fields=["is_active"])
    assert compose_event_mail(notice) == OutboundMailError.RECIPIENT_UNAVAILABLE

    system.member.is_active = True
    system.member.save(update_fields=["is_active"])
    system.member.email = "administrator@example.com"
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, primary=True, verified=True
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert compose_event_mail(notice) == OutboundMailError.SUBJECT_UNAVAILABLE
    schedule.delete()
    assert compose_event_mail(notice) == OutboundMailError.SUBJECT_UNAVAILABLE


def test_erasing_an_unverified_account_keeps_a_stop_for_a_listed_address() -> None:
    system = make_system(approved=True)
    person = member(system, ADDRESS, verified=False)
    schedule = save_forecast_schedule(system, [ADDRESS])
    token = stop_token(forecast(queue_forecast_slot(schedule, 0)))
    assert confirmed_post(Client(), STOP, {"token": token}) == 204

    erase_account(person.pk, execute=True)

    schedule.refresh_from_db()
    assert schedule.stopped_recipients == [ADDRESS]
    assert effective_recipients(schedule) == []
