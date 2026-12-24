from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.core import mail

from pyracast.forecast_method.contract import Member, MethodInput, MethodOutput
from pyracast.forecasts.models import CollectionJob
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.notifications import reminder_slot
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.send_window import regular_deadline, regular_slot
from pyracast.orchestration.delivery_health import Window, check, listed
from pyracast.plants.models import MethodIssueVersion
from tests.support.deferrals import reset_deferrals
from tests.support.late_morning import plant_at_the_same_point, stop
from tests.support.morning import (
    DAY,
    GATE_ICON,
    GFS,
    HOUR,
    ICON,
    MINUTE,
    REFERENCE,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_loads import verified_absence
from tests.support.weather_roads import Answer, asked, refused, weather_roads

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
NEVER = "23:59"
QUIET_CHECKS = (
    "overdue_notifications",
    "regular_mail_not_planned",
    "overdue_method_jobs",
    "overdue_forecast_updates",
)


def at(clock: str) -> datetime:
    hour, minute = map(int, clock.split(":"))
    local = datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute, tzinfo=ISTANBUL)
    return local.astimezone(UTC)


def clocks(first: str, last: str) -> list[datetime]:
    return [at(first) + n * MINUTE for n in range((at(last) - at(first)) // MINUTE + 1)]


def published(morning: Morning, runs: Mapping[Member, str]) -> Answer:
    """Each named run is there from its time on; every other run always."""

    def answer(request: httpx.Request) -> httpx.Response:
        late = any(is_gate(request, m) and morning.now < at(clock) for m, clock in runs.items())
        return verified_absence(request) if late else weather(request)

    return answer


def in_the_store(morning: Morning, runs: Mapping[Member, str]) -> Answer:
    answer = published(morning, runs)

    def read(request: httpx.Request) -> httpx.Response:
        found = answer(request)
        return found if found.status_code == 200 else httpx.Response(404)

    return read


def arriving(morning: Morning, runs: Mapping[Member, str]) -> None:
    answer = published(morning, runs)
    weather_roads(morning, in_the_store(morning, runs), paid=answer, free=answer)


def before_the_email(morning: Morning, runs: Mapping[Member, str]) -> None:
    morning.hold_previous()
    morning_version(morning)
    arriving(morning, runs)
    for moment in (*WINDOW, at("09:25")):
        morning.cycle(moment)


def dispatch(
    morning: Morning, first: str, last: str, *, each: Callable[[datetime], None] | None = None
) -> list[str]:
    """The dispatcher and the workers at every minute; the clock of each email that left."""
    left = []
    for moment in clocks(first, last):
        morning.cycle(moment)
        if each:
            each(moment)
        left += [
            f"{moment.astimezone(ISTANBUL):%H:%M}"
            for pk in pending_notification_ids(moment)
            if process_notification(pk, moment)
        ]
    return left


def runs_of_the_email() -> dict[str, str]:
    delivery = NotificationDelivery.objects.get(gate="", status="sent")
    assert delivery.method_issue is not None
    assert delivery.method_issue.target_date == TOMORROW
    assert delivery.forecast_kind == "current"
    return {
        member: run["initialised_at"]
        for member, run in delivery.method_issue.inputs["target_runs"].items()
    }


def quiet(moment: datetime) -> None:
    window = Window(moment, 5 * MINUTE)
    for key in QUIET_CHECKS:
        assert not listed(check(key), window).exists(), (key, moment)


@pytest.mark.parametrize(
    ("arrival", "leaves", "carried", "looks", "in_vain"),
    [
        ("08:40", "09:30", True, 0, 0),
        ("09:31", "09:35", True, 2, 1),
        ("09:46", "09:50", True, 5, 4),
        ("09:51", "09:50", False, 6, 5),
        ("09:59", "09:50", False, 6, 6),
        (NEVER, "09:50", False, 6, 6),
    ],
)
def test_the_one_email_leaves_with_the_late_run_or_after_the_last_look_for_it(
    morning: Morning, arrival: str, leaves: str, carried: bool, looks: int, in_vain: int
) -> None:
    before_the_email(morning, {ICON: arrival})
    before = len(morning.received)

    assert dispatch(morning, "09:30", "10:05", each=quiet) == [leaves]

    assert len(mail.outbox) == 1
    assert (runs_of_the_email()[ICON] == GATE_ICON.isoformat()) is carried
    assert all(is_gate(request, ICON) for request in morning.received[before:])
    # A look asks the services after the paid one only for a run that the paid one still lacks.
    assert Counter(road for road, _ in asked(morning)[before:]) == Counter(
        paid=looks, store=in_vain, free=in_vain
    )
    assert "Sent late" not in str(mail.outbox[0].body)


def test_a_run_without_the_daylight_of_tomorrow_is_still_awaited(morning: Morning) -> None:
    before_the_email(morning, {ICON: NEVER})
    noon_tomorrow = (datetime(2026, 12, 4, 9, tzinfo=GATE_ICON.tzinfo) - GATE_ICON) // HOUR
    morning.transport(
        lambda request: weather(request, missing=noon_tomorrow if is_gate(request, ICON) else None)
    )

    assert dispatch(morning, "09:30", "10:00") == ["09:50"]

    assert runs_of_the_email()[ICON] != GATE_ICON.isoformat()


def test_one_of_two_late_runs_is_carried_while_the_other_is_awaited(morning: Morning) -> None:
    before_the_email(morning, {ICON: "09:33", GFS: NEVER})

    assert dispatch(morning, "09:30", "10:00") == ["09:50"]

    runs = runs_of_the_email()
    assert runs[ICON] == GATE_ICON.isoformat()
    assert runs[GFS] != GATE_ICON.isoformat()


@pytest.mark.parametrize(
    ("store", "free", "leaves", "carried"),
    [
        (NEVER, "08:40", "09:30", True),
        (NEVER, "09:31", "09:35", True),
        ("09:46", NEVER, "09:50", True),
        (NEVER, NEVER, "09:50", False),
    ],
)
def test_a_refused_key_leaves_the_email_to_what_the_other_roads_bring(
    morning: Morning, store: str, free: str, leaves: str, carried: bool
) -> None:
    morning.hold_previous()
    morning_version(morning)
    weather_roads(
        morning, in_the_store(morning, {ICON: store}), free=published(morning, {ICON: free})
    )
    for moment in (*WINDOW, at("09:25")):
        morning.cycle(moment)

    assert dispatch(morning, "09:30", "10:00", each=quiet) == [leaves]

    assert (runs_of_the_email()[ICON] == GATE_ICON.isoformat()) is carried


@pytest.mark.parametrize(("returns", "leaves"), [("09:33", "09:35"), (NEVER, "09:50")])
def test_both_services_refused_the_email_waits_only_while_the_store_may_still_answer(
    morning: Morning, returns: str, leaves: str
) -> None:
    before_the_email(morning, {ICON: NEVER})

    def store(request: httpx.Request) -> httpx.Response:
        return weather(request) if morning.now >= at(returns) else httpx.Response(503)

    weather_roads(morning, store, free=refused)

    assert dispatch(morning, "09:30", "10:00") == [leaves]

    assert (runs_of_the_email()[ICON] == GATE_ICON.isoformat()) is (returns != NEVER)


def test_a_lost_worker_and_a_restart_cost_neither_the_wait_nor_the_email(
    morning: Morning,
) -> None:
    before_the_email(morning, {ICON: NEVER})
    assert dispatch(morning, "09:30", "09:44") == []
    morning.transport(stop)
    with pytest.raises(SystemExit):
        morning.cycle(at("09:45"))
    reset_deferrals(morning.monkeypatch)
    arriving(morning, {ICON: "09:46"})

    assert dispatch(morning, "09:49", "10:05") == ["09:50"]

    assert runs_of_the_email()[ICON] == GATE_ICON.isoformat()
    assert len(mail.outbox) == 1


def test_a_worker_lost_at_the_end_of_the_wait_leaves_the_email_in_time(morning: Morning) -> None:
    before_the_email(morning, {ICON: NEVER})
    assert dispatch(morning, "09:30", "09:44") == []
    morning.transport(stop)
    with pytest.raises(SystemExit):
        morning.cycle(at("09:45"))
    with pytest.raises(SystemExit):
        morning.cycle(at("09:50"))
    arriving(morning, {ICON: NEVER})

    assert dispatch(morning, "09:51", "09:59") == ["09:55"]


@pytest.mark.parametrize("saved", ["09:26", "09:40"])
def test_the_forecast_follows_an_outage_saved_during_the_wait_before_the_email_leaves(
    morning: Morning, saved: str
) -> None:
    before_the_email(morning, {ICON: NEVER})
    CollectionJob.objects.update(status="succeeded")

    def outage(moment: datetime) -> None:
        if moment == at(saved):
            morning.outage(at("00:00"), None, panels_mw=60)
        quiet(moment)

    assert dispatch(morning, "09:26", "10:20", each=outage) == ["09:50"]

    delivery = NotificationDelivery.objects.get(gate="", status="sent")
    assert delivery.tomorrow_update_status == ""
    recalculated = MethodIssueVersion.objects.filter(issue=delivery.method_issue)
    assert at(saved) < recalculated.get().committed_at < at("09:50")


def test_the_email_of_a_morning_that_brings_no_forecast_leaves_in_time_with_the_last_one(
    morning: Morning,
) -> None:
    def fails(version: str, inputs: MethodInput) -> MethodOutput:
        raise ValueError("Forecast calculation failed")

    morning.hold_previous()
    morning_version(morning)
    morning.cycle(REFERENCE - DAY)
    morning.monkeypatch.setattr(issue, "forecast", fails)
    for moment in (*WINDOW, at("09:25")):
        morning.cycle(moment)

    (left,) = dispatch(morning, "09:30", "10:00")

    assert left <= "09:55"
    assert NotificationDelivery.objects.get(status="sent").forecast_kind == "saved_complete"


def test_plants_at_one_place_wait_together_on_one_request(morning: Morning) -> None:
    other = plant_at_the_same_point(morning)
    before_the_email(morning, {ICON: "09:33"})
    before = len(morning.received)

    dispatch(morning, "09:30", "09:40")

    assert [road for road, _ in asked(morning)[before:]] == ["paid", "store", "free", "paid"]
    assert MethodSlotJob.objects.filter(plant=other, slot_at=REFERENCE, status="succeeded").exists()


@pytest.mark.parametrize("kind", ["record_too_short", "update", "late_email"])
def test_what_no_late_run_can_better_does_not_wait(morning: Morning, kind: str) -> None:
    before_the_email(morning, {ICON: NEVER})
    morning.cycle(at("09:30"))
    delivery = NotificationDelivery.objects.get(scheduled_for=at("09:30"))
    now = at("09:31")
    assert reminder_slot.method_waiting(delivery, morning.plant.pk, now)
    if kind == "record_too_short":
        morning.monkeypatch.setattr(reminder_slot, "last_look", lambda _: ())
        morning.monkeypatch.setattr(reminder_slot, "days_on_page", lambda *_: {})
    elif kind == "update":
        delivery.gate = "sale"
        delivery.target_date = TOMORROW
        delivery.cutoff_at = at("12:25")
    else:
        delivery.preparation_deadline += 15 * MINUTE
    assert not reminder_slot.method_waiting(delivery, morning.plant.pk, now)


@pytest.mark.parametrize("day", [date(2027, 3, 28), date(2027, 7, 1), date(2027, 10, 31)])
def test_the_email_of_a_plant_abroad_waits_until_the_same_local_time(day: date) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    limit = regular_deadline(regular_slot(day, "Europe/Berlin")).astimezone(berlin)
    assert (limit.date(), limit.time().isoformat("minutes")) == (day, "09:55")
    assert limit + timedelta(minutes=5) == datetime(day.year, day.month, day.day, 10, tzinfo=berlin)
