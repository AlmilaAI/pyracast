from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from typing import cast

import httpx
import pytest
from django.conf import LazySettings
from django.db import connections
from django.urls import reverse
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.accounting import expire_standalone_receipt
from pyracast.hosted_weather.capacity import item_spec
from pyracast.hosted_weather.models import (
    HostedRun,
    Usage,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.method_forecasts.access_probe import deliver_access_probe, dispatch_access_probe
from pyracast.method_forecasts.weather_accounts import (
    change_weather_credential,
    resolve_weather_incident,
)
from pyracast.method_forecasts.weather_requests import DatabaseExchangeMeter
from pyracast.notifications.preparation import compose
from pyracast.openmeteo.access import ROADS, Mode, Road, configured_access
from pyracast.openmeteo.client import ExchangeOutcome
from pyracast.openmeteo.fetch import fetch_from_files
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.kinds import WEATHER_ACCESS
from pyracast.weather_centres.reads import icon_answer
from tests.support.api import verified_admin
from tests.support.delivery_health import alarm_count
from tests.support.hosted_weather import POINT
from tests.support.late_morning import reminder
from tests.support.morning import (
    CATCH_UP,
    DAY,
    GATE_ICON,
    HOUR,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_accounts import key_refusal, refuse_account
from tests.support.weather_loads import verified_absence
from tests.support.weather_roads import centre_keeps

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]
FIRST_LATE_CHECK = CATCH_UP[0]
MAIL = REFERENCE + 20 * MINUTE
BEFORE_THE_MAIL = [WINDOW[-1] - 15 * MINUTE, WINDOW[-1] - 5 * MINUTE]
AFTER_THE_MAIL = [FIRST_LATE_CHECK - 15 * MINUTE, FIRST_LATE_CHECK - 5 * MINUTE]
QUOTA = {"error": True, "reason": "Your API key is over quota."}

type Answer = Callable[[httpx.Request], httpx.Response]


def _probes() -> list[WeatherReceipt]:
    return list(
        WeatherReceipt.objects.filter(purpose="access_probe", armed_at__isnull=False).order_by(
            "armed_at"
        )
    )


def _sent_at() -> list[datetime]:
    return [probe.armed_at for probe in _probes() if probe.armed_at]


def _open() -> list[str]:
    return list(
        WeatherIncident.objects.filter(status="open").order_by("pk").values_list("kind", flat=True)
    )


def _refuse_morning(morning: Morning, status: int = 403) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(lambda _: key_refusal(status))
    morning.cycle(REFERENCE + TICK)


def _published(at: datetime) -> list[int]:
    broker = StubBroker()
    actor = WEATHER_ACCESS.make_actor(broker)
    count = dispatch_access_probe(actor, now=at)
    queue = broker.queues[WEATHER_ACCESS.queue]
    services = [Message.decode(queue.get_nowait()).args[0] for _ in range(count)]
    broker.close()
    return services


def _probe(morning: Morning, at: datetime) -> int:
    """One dispatcher turn for the probe alone, delivered at once; returns the requests sent."""
    morning.now = at
    before = len(morning.received)
    for service_id in _published(at):
        deliver_access_probe(service_id)
    return len(morning.received) - before


def _icon_run_mailed(at: datetime) -> str:
    issue = compose(reminder(), at).issue
    assert issue is not None
    assert issue.target_date == TOMORROW
    return str(issue.inputs["target_runs"][ICON]["initialised_at"])


def _morning_until_the_first_late_check(morning: Morning) -> None:
    for at in (REFERENCE + MINUTE, *WINDOW[1:], *AFTER_THE_MAIL, FIRST_LATE_CHECK):
        morning.cycle(at + TICK)


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, "authentication_failed"),
        (401, "authentication_failed"),
        (403, "unknown_denial"),
    ],
)
def test_an_access_repaired_after_the_mail_brings_the_run_at_the_first_late_check(
    morning: Morning, status: int, kind: str
) -> None:
    morning.access_probes = True
    _refuse_morning(morning, status)
    assert _open() == [kind]
    repaired = AFTER_THE_MAIL[0] + 2 * MINUTE
    morning.transport(
        lambda request: weather(request) if morning.now >= repaired else key_refusal(status)
    )

    _morning_until_the_first_late_check(morning)

    asked = (REFERENCE + MINUTE, BEFORE_THE_MAIL[1], *AFTER_THE_MAIL)
    assert _sent_at() == [at + TICK for at in asked]
    accepted = _probes()[-1]
    closed = WeatherIncident.objects.get()
    assert (closed.status, closed.resolution_evidence_kind) == ("resolved", "request_accepted")
    assert closed.resolution_reference == str(accepted.token)
    assert closed.resolution_evidence_at == accepted.settled_at
    assert _icon_run_mailed(FIRST_LATE_CHECK + TICK) == GATE_ICON.isoformat()
    assert {probe.usage_class for probe in _probes()} == {Usage.MORNING}
    usage = WeatherUsage.objects.get(usage_class=Usage.MORNING, utc_date=REFERENCE.date())
    assert usage.calls == len(morning.received) + 1


def test_an_access_repaired_before_the_morning_reaches_the_daily_mail(morning: Morning) -> None:
    morning.access_probes = True
    morning.hold_previous()
    morning_version(morning)
    refuse_account(REFERENCE - 2 * HOUR)
    morning.transport()

    for at in (BEFORE_THE_MAIL[0], *WINDOW, MAIL):
        morning.cycle(at + TICK)

    assert _sent_at() == [BEFORE_THE_MAIL[0] + TICK]
    assert _open() == []
    assert _icon_run_mailed(MAIL + TICK) == GATE_ICON.isoformat()


def test_a_lasting_refusal_leaves_the_mail_on_held_weather_and_the_alarm_standing(
    morning: Morning,
) -> None:
    morning.access_probes = True
    _refuse_morning(morning)
    held = HostedRun.objects.count()

    _morning_until_the_first_late_check(morning)

    assert len(morning.received) == 1 + len(_probes()) == 5
    assert HostedRun.objects.count() == held
    assert _icon_run_mailed(MAIL) < GATE_ICON.isoformat()
    assert alarm_count("weather_history_stopped", FIRST_LATE_CHECK + TICK) == 1


@pytest.mark.parametrize("opened_by", ["morning", "satellite"])
def test_a_lasting_refusal_is_asked_once_an_hour_and_twice_before_each_deciding_check(
    morning: Morning, opened_by: str
) -> None:
    if opened_by == "morning":
        _refuse_morning(morning)
    else:
        morning.hold_previous()
        morning.cycle(REFERENCE + TICK, deliver=False)
        refuse_account(morning.now)
    morning.transport(lambda _: key_refusal(403))
    for turn in range(1, 25 * 12):
        _probe(morning, REFERENCE + 5 * turn * MINUTE)

    hourly = [AFTER_THE_MAIL[-1] + n * HOUR for n in range(1, 24)]
    next_morning = [mark + 24 * HOUR for mark in (*BEFORE_THE_MAIL, *AFTER_THE_MAIL)]
    assert _sent_at() == [BEFORE_THE_MAIL[1], *AFTER_THE_MAIL, *hourly, *next_morning]
    assert len(morning.received) == len(_probes())
    assert _open() == ["unknown_denial"]


def test_a_service_that_refuses_only_satellite_requests_is_reopened_at_most_once_an_hour(
    morning: Morning,
) -> None:
    _refuse_morning(morning)
    morning.transport()
    start = REFERENCE + 2 * HOUR
    assert _probe(morning, start) == 1
    assert _open() == []
    refuse_account(morning.now)
    assert [_probe(morning, start + n * MINUTE) for n in (5, 30, 59)] == [0, 0, 0]
    assert _open() == ["unknown_denial"]
    assert _probe(morning, start + HOUR) == 1
    assert _open() == []


def test_an_accepted_request_also_ends_a_used_up_quota(morning: Morning) -> None:
    _refuse_morning(morning)
    morning.transport(lambda _: httpx.Response(403, json=QUOTA))
    assert _probe(morning, REFERENCE + MINUTE) == 1
    assert _open() == ["unknown_denial", "quota_exceeded"]
    morning.transport()
    assert _probe(morning, REFERENCE + 2 * HOUR) == 1
    assert _open() == []


@pytest.mark.parametrize("hold", ["paused", "changed_key", "rate_limit", "accepted"])
def test_no_probe_is_sent_while_something_else_holds_the_account(
    morning: Morning, settings: LazySettings, hold: str
) -> None:
    _refuse_morning(morning)
    _, admin = verified_admin()
    later = REFERENCE + 2 * HOUR
    if hold == "paused":
        change_weather_credential(Platform(admin), "pause", "")
    elif hold == "changed_key":
        settings.PYRACAST_OPENMETEO_API_KEY = "another-key"
    elif hold == "rate_limit":
        morning.transport(lambda _: httpx.Response(429, headers={"Retry-After": "10800"}))
        assert _probe(morning, REFERENCE + MINUTE) == 1
    else:
        morning.transport()
        assert _probe(morning, REFERENCE + MINUTE) == 1
        assert _open() == []
    morning.transport()
    assert _probe(morning, later) == 0
    deliver_access_probe(WeatherService.objects.get(mode="paid").pk)
    assert not morning.received


def _unanswered(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no answer", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        _unanswered,
        verified_absence,
        lambda _: httpx.Response(503),
        lambda _: httpx.Response(200, json={"hourly": {}}),
    ],
    ids=["timeout", "run-unavailable", "server-error", "unreadable"],
)
def test_an_answer_that_is_not_the_run_closes_nothing_and_counts_as_the_hours_probe(
    morning: Morning, answer: Answer
) -> None:
    _refuse_morning(morning)
    before = WeatherIncident.objects.values().get()
    morning.transport(answer)
    start = REFERENCE + 2 * HOUR
    assert _probe(morning, start) == 1
    assert WeatherIncident.objects.values().get() == before
    morning.transport()
    assert _probe(morning, start + 59 * MINUTE) == 0
    assert _probe(morning, start + HOUR) == 1
    assert _open() == []


def test_probe_asks_for_a_run_that_the_paid_service_had(morning: Morning) -> None:
    _refuse_morning(morning)
    roads = cast("dict[Mode, tuple[Road, ...]]", ROADS)
    morning.monkeypatch.setitem(roads, Mode.PAID, (Road.PAID, Road.DWD))
    centre_keeps(GATE_ICON)
    window = HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    road = configured_access().by(Road.DWD)
    model = Model.ICON_GLOBAL
    series = fetch_from_files(
        icon_answer, road, model, POINT, GATE_ICON, window, now=lambda: REFERENCE
    )
    item = HistoryItem(model, "single_run", GATE_ICON, window)
    assert store_series(item, series, POINT, version=1, clock=lambda: REFERENCE) == "stored"
    morning.transport()

    assert _probe(morning, morning.now + HOUR) == 1

    assert morning.received[-1].url.params["run"] < f"{GATE_ICON:%Y-%m-%dT%H:%M}"


@pytest.mark.parametrize("missing", ["held_run", "paid_key"])
def test_nothing_is_asked_without_a_held_run_or_the_paid_key(
    morning: Morning, settings: LazySettings, missing: str
) -> None:
    if missing == "paid_key":
        _refuse_morning(morning)
        settings.PYRACAST_OPENMETEO_API_KEY = ""
    else:
        refuse_account(morning.now)
    morning.transport()
    assert _published(morning.now) == []
    deliver_access_probe(WeatherService.objects.get(mode="paid").pk)
    assert not morning.received
    assert _open() == ["unknown_denial"]


def test_two_workers_at_once_send_one_probe(morning: Morning) -> None:
    _refuse_morning(morning)
    morning.now = REFERENCE + 2 * HOUR
    service = WeatherService.objects.get(mode="paid")
    ready = Barrier(2)

    def answer(request: httpx.Request) -> httpx.Response:
        deliver_access_probe(service.pk)
        return key_refusal(403)

    morning.transport(answer)

    def deliver() -> None:
        try:
            ready.wait(timeout=5)
            deliver_access_probe(service.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        for result in [workers.submit(deliver) for _ in range(2)]:
            result.result(timeout=20)
    assert len(morning.received) == len(_probes()) == 1


def test_an_accepted_probe_leaves_a_refusal_it_was_not_sent_for(morning: Morning) -> None:
    _refuse_morning(morning)
    _, admin = verified_admin()
    seen = WeatherIncident.objects.get()

    def answer(request: httpx.Request) -> httpx.Response:
        morning.now += TICK
        assert resolve_weather_incident(
            Platform(admin),
            seen.pk,
            expected_generation=seen.generation,
            evidence_kind="provider_clarification",
            evidence_at=morning.now,
            evidence_reference="Ticket 18",
            remedy_note="Provider confirmed access restored.",
        )
        refuse_account(morning.now)
        return weather(request)

    morning.transport(answer)
    assert _probe(morning, REFERENCE + 2 * HOUR) == 1
    seen.refresh_from_db()
    assert seen.resolution_reference == "Ticket 18"
    assert WeatherIncident.objects.exclude(pk=seen.pk).get().status == "open"


def test_an_accepted_probe_leaves_a_refusal_observed_again_after_it_was_sent(
    morning: Morning,
) -> None:
    morning.now = REFERENCE - TICK
    meter = DatabaseExchangeMeter(configured_access(), Usage.MORNING, timezone.now)
    earlier = meter.prepare(item_spec("single_run"), morning.now)
    earlier.before_send()
    _refuse_morning(morning)
    morning.now = REFERENCE + 2 * MINUTE
    expire_standalone_receipt(earlier.token, timezone.now)

    def answer(request: httpx.Request) -> httpx.Response:
        morning.now += TICK
        earlier.finish(ExchangeOutcome(403, error_code="provider_access_denied"), morning.now)
        return weather(request)

    morning.transport(answer)
    assert _probe(morning, REFERENCE + 2 * HOUR) == 1
    assert _open() == ["unknown_denial"]


def test_a_key_changed_while_the_probe_is_out_stays_for_a_person_to_confirm(
    morning: Morning, settings: LazySettings
) -> None:
    _refuse_morning(morning, 401)
    _, admin = verified_admin()

    def answer(request: httpx.Request) -> httpx.Response:
        change_weather_credential(Platform(admin), "pause", "")
        morning.now += 2 * MINUTE
        expire_standalone_receipt(_probes()[-1].token, timezone.now)
        settings.PYRACAST_OPENMETEO_API_KEY = "another-key"
        change_weather_credential(Platform(admin), "attest", "release-8")
        return weather(request)

    morning.transport(answer)
    assert _probe(morning, REFERENCE + 2 * HOUR) == 1
    assert WeatherService.objects.get(mode="paid").credential_generation == 2
    assert _open() == ["authentication_failed"]
    morning.transport()
    assert _probe(morning, REFERENCE + 4 * HOUR) == 0
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_settings")).content.decode()
    assert "Resolve the open incident below." in page
    assert "The paid access returns by itself" not in page


def test_settings_says_when_access_opened_again_by_itself(morning: Morning) -> None:
    _refuse_morning(morning)
    client, _ = verified_admin()
    page = reverse("admin:workspace_settings")
    assert "accepted again" not in client.get(page).content.decode()
    morning.transport()
    _probe(morning, REFERENCE + 2 * HOUR)
    text = client.get(page).content.decode()
    assert "A refused weather request was accepted again on 3 Dec 2026, 10:40" in text
    assert "refused and accepted again" not in text
# Run once beside this change.
