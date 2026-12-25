from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.core import mail
from django.core.mail import EmailMessage
from django.db import DatabaseError, connection
from django.test import Client

from pyracast import provider_retry
from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.forecast_method.contract import MethodInput, MethodOutput
from pyracast.incidents.operations import finish_incident
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import issue, runtime
from pyracast.method_forecasts.forecast_update_scope import eligible_live_issues
from pyracast.method_forecasts.issued_days import forward_identity
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.readiness import issued_as_the_plant_is_now
from pyracast.method_forecasts.retrospective import issue_keys
from pyracast.method_forecasts.weather_accounts import resolve_weather_incident
from pyracast.notifications import jobs, preparation, send_window
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.models import DEFAULT_SEND_TIME, NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.preparation import ProductionDays
from pyracast.notifications.reminder_slot import method_waiting
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.send_window import regular_deadline, regular_slot
from pyracast.orchestration.delivery_health import Window, check, listed
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.issued_forecasts import day_ahead_issues
from pyracast.plants.method_outlook import has_settled_forecast
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from tests.support.api import verified_admin
from tests.support.deferrals import reset_deferrals
from tests.support.invariants import stored_again
from tests.support.late_morning import plant_at_the_same_point
from tests.support.method_issues import VERSION, enrol_capacity, issue_only_by
from tests.support.morning import (
    AFTER,
    DAY,
    GATE_ICON,
    ICON,
    MINUTE,
    REFERENCE,
    TODAY,
    TOMORROW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.notification_transmission import replying
from tests.support.notifications import member_set
from tests.support.weather_accounts import refuse_account
from tests.support.weather_loads import verified_absence

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
NEVER = "23:59"
UPKEEP = ("reconcile", "retention")
QUIET_CHECKS = (
    "overdue_notifications",
    "regular_mail_not_planned",
    "overdue_method_jobs",
    "overdue_forecast_updates",
)


def at(clock: str, day: date = TODAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ISTANBUL).astimezone(UTC)


def clocks(first: str, last: str, day: date = TODAY) -> list[datetime]:
    """Every minute around the email, every fifth one before and after."""
    start, end = at(first, day), at(last, day)
    minutes = [start + n * MINUTE for n in range((end - start) // MINUTE + 1)]
    return [
        moment
        for moment in minutes
        if moment == start
        or moment.minute % 5 == 0
        or at("08:55", day) <= moment <= at("09:10", day)
    ]


def held_before(morning: Morning) -> None:
    enqueue_due(REFERENCE - MINUTE)
    morning.hold_previous()
    morning_version(morning)


def icon_arrives(morning: Morning, clock: str) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        late = is_gate(request, ICON) and morning.now < at(clock)
        return verified_absence(request) if late else weather(request)

    morning.transport(answer)


def mails(moment: datetime) -> list[str]:
    ids = dict.fromkeys((*enqueue_due(moment), *pending_notification_ids(moment)))
    return [
        f"{moment.astimezone(ISTANBUL):%H:%M}" for pk in ids if process_notification(pk, moment)
    ]


def dispatch(
    morning: Morning,
    first: str,
    last: str,
    *,
    each: Callable[[datetime], None] = lambda _: None,
    day: date = TODAY,
) -> list[str]:
    """The dispatcher and the workers at each clock; the clock of each email that left.

    Upkeep of other records takes no part in an email and runs every quarter of an hour.
    """
    left = []
    for moment in clocks(first, last, day):
        morning.now = moment
        each(moment)
        morning.cycle(moment, leave_out=() if moment.minute % 15 == 0 else UPKEEP)
        left += mails(morning.now)
    return left


def quiet(moment: datetime) -> None:
    window = Window(moment, 5 * MINUTE)
    for key in QUIET_CHECKS:
        assert not listed(check(key), window).exists(), (key, moment)


def todays_email() -> NotificationDelivery:
    return NotificationDelivery.objects.get(gate="", scheduled_for__date=TODAY)


def regular_email() -> NotificationDelivery:
    delivery = todays_email()
    assert delivery.status == "sent"
    assert delivery.method_issue is not None
    assert delivery.method_issue.target_date == TOMORROW
    return delivery


def carries_the_icon_run(delivery: NotificationDelivery) -> bool:
    assert delivery.method_issue is not None
    run = delivery.method_issue.inputs["target_runs"][ICON]["initialised_at"]
    return bool(run == GATE_ICON.isoformat())


def newest_forecast_has_the_icon_run(morning: Morning) -> bool:
    row = morning.rows().filter(target_date=TOMORROW).latest("issued_at")
    return bool(row.inputs["target_runs"][ICON]["initialised_at"] == GATE_ICON.isoformat())


def lower_without_the_icon_run(morning: Morning, share: float) -> None:
    fake = issue.forecast

    def forecast(version: str, inputs: MethodInput) -> MethodOutput:
        complete = {
            run.day for run in inputs.runs if run.member == ICON and run.initialised_at == GATE_ICON
        }
        output = fake(version, inputs)
        days = tuple(
            day
            if day.day in complete
            else replace(
                day,
                hours=tuple(
                    replace(hour, power_mw=(hour.power_mw or 0) * share) for hour in day.hours
                ),
            )
            for day in output.days
        )
        return replace(output, days=days)

    morning.monkeypatch.setattr(issue, "forecast", forecast)
    morning.monkeypatch.setattr(issue, "VERSIONS", {VERSION: forecast})


def calculation_fails_until(morning: Morning, clock: str) -> None:
    fake = issue.forecast

    def forecast(version: str, inputs: MethodInput) -> MethodOutput:
        if morning.now < at(clock):
            raise ValueError("Forecast calculation failed")
        return fake(version, inputs)

    morning.monkeypatch.setattr(issue, "forecast", forecast)
    morning.monkeypatch.setattr(issue, "VERSIONS", {VERSION: forecast})


@pytest.mark.parametrize(
    ("arrival", "carried", "renewed"),
    [("08:40", True, True), ("08:46", True, True), ("09:12", False, True), (NEVER, False, False)],
)
def test_the_email_leaves_at_nine_whatever_weather_is_missing(
    morning: Morning, arrival: str, carried: bool, renewed: bool
) -> None:
    held_before(morning)
    icon_arrives(morning, arrival)

    assert dispatch(morning, "08:40", "10:30", each=quiet) == ["09:00"]

    assert len(mail.outbox) == 1
    assert "Sent late" not in str(mail.outbox[0].body)
    assert regular_email().forecast_kind == "current"
    assert carries_the_icon_run(regular_email()) is carried
    assert newest_forecast_has_the_icon_run(morning) is renewed


@pytest.mark.parametrize(("share", "updates"), [(0.99, []), (0.8, ["09:40"])])
def test_the_run_that_comes_after_the_email_mails_only_a_real_change(
    morning: Morning, share: float, updates: list[str]
) -> None:
    held_before(morning)
    lower_without_the_icon_run(morning, share)
    icon_arrives(morning, "09:12")

    assert dispatch(morning, "08:40", "11:00") == ["09:00", *updates]


def test_late_weather_is_looked_for_at_the_next_two_looks_of_each_hour(morning: Morning) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)
    assert dispatch(morning, "08:40", "08:59") == []
    looks = []
    for moment in clocks("09:00", "10:00"):
        before = len(morning.received)
        morning.cycle(moment)
        if len(morning.received) > before:
            looks.append(f"{moment.astimezone(ISTANBUL):%H:%M}")

    assert looks == ["09:25", "09:55"]


def test_a_calculation_that_runs_at_nine_is_waited_for(morning: Morning) -> None:
    held_before(morning)
    icon_arrives(morning, "08:40")
    during: list[str] = []

    def three_minutes() -> None:
        if not during:
            for moment in clocks("08:59", "09:02"):
                morning.now = moment
                during.extend(mails(moment) or ["held"])

    morning_version(morning, before_return=three_minutes)
    calculation_fails_until(morning, "08:59")
    morning.monkeypatch.setattr(
        runtime, "next_retry_at", lambda now, _attempts: max(now + MINUTE, at("08:59"))
    )

    assert dispatch(morning, "08:40", "08:59") == []
    assert during == ["held"] * 4

    assert dispatch(morning, "09:03", "10:30") == ["09:03"]

    assert regular_email().forecast_kind == "current"


@pytest.mark.parametrize(
    ("recovers", "leaves", "kind"),
    [
        ("08:56", "09:00", "current"),
        ("09:01", "09:05", "current"),
        (NEVER, "09:05", "saved_complete"),
    ],
)
def test_a_failed_calculation_is_repeated_and_holds_the_email_for_minutes_at_most(
    morning: Morning, recovers: str, leaves: str, kind: str
) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)
    morning.cycle(REFERENCE - DAY)
    calculation_fails_until(morning, recovers)
    morning.monkeypatch.setattr(runtime, "next_retry_at", lambda now, _attempts: now + 5 * MINUTE)

    assert dispatch(morning, "08:40", "09:20", each=quiet) == [leaves]

    assert todays_email().forecast_kind == kind


def test_a_morning_without_any_calculation_left_to_repeat_leaves_at_nine(
    morning: Morning,
) -> None:
    held_before(morning)
    icon_arrives(morning, "08:40")
    morning.cycle(REFERENCE - DAY)
    calculation_fails_until(morning, NEVER)
    morning.monkeypatch.setattr(runtime, "next_retry_at", lambda now, _attempts: now + MINUTE)

    assert dispatch(morning, "08:40", "09:20") == ["09:00"]

    assert todays_email().forecast_kind == "saved_complete"


@pytest.mark.parametrize("held", [False, True])
def test_a_refused_first_send_is_repeated_before_ten_past_nine(
    morning: Morning, held: bool
) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)
    morning.monkeypatch.setattr(
        provider_retry, "draw_jitter_seconds", lambda: provider_retry.MAX_JITTER_SECONDS
    )
    morning.cycle(REFERENCE - DAY)
    if held:
        assert dispatch(morning, "08:40", "08:50") == []
        MethodSlotJob.objects.filter(slot_at=REFERENCE).update(
            status="running", lease_token=uuid4(), lease_expires_at=at("09:30")
        )
    attempts: list[datetime] = []

    def refuse_first(_: EmailMessage) -> None:
        attempts.append(morning.now)
        if len(attempts) == 1:
            raise NotSentError

    with replying(refuse_first) as sent:
        (left,) = dispatch(morning, "08:51" if held else "08:40", "09:30")

    assert attempts[0] == at("09:06" if held else "09:00")
    assert left < "09:10"
    assert len(sent) == 1


@pytest.mark.parametrize("read_again", ["09:01", "09:06"])
def test_failed_preparations_do_not_delay_the_repeat_of_a_refused_send(
    morning: Morning, read_again: str
) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)
    morning.monkeypatch.setattr(
        provider_retry, "draw_jitter_seconds", lambda: provider_retry.MAX_JITTER_SECONDS
    )
    precompute = preparation.precompute_production

    def unreadable_at_first(*arguments: Any) -> ProductionDays:
        if morning.now < at(read_again):
            raise DatabaseError
        return precompute(*arguments)

    morning.monkeypatch.setattr(jobs, "precompute_production", unreadable_at_first)
    refusals = iter([NotSentError])

    def refuse_first(_: EmailMessage) -> None:
        if refusal := next(refusals, None):
            raise refusal

    with replying(refuse_first):
        (left,) = dispatch(morning, "08:40", "09:30")

    assert read_again < left < "09:10"


def test_a_worker_lost_just_before_nine_and_a_restart_cost_neither_forecast_nor_email(
    morning: Morning,
) -> None:
    held_before(morning)
    icon_arrives(morning, "08:40")

    def dies() -> None:
        raise SystemExit

    calculation_fails_until(morning, "08:59")
    morning.monkeypatch.setattr(
        runtime, "next_retry_at", lambda now, _attempts: max(now + MINUTE, at("08:59"))
    )
    assert dispatch(morning, "08:40", "08:58") == []
    with morning.monkeypatch.context() as patch:
        patch.setattr(issue, "forecast", lambda *_: dies())
        with pytest.raises(SystemExit):
            morning.cycle(at("08:59"))
    reset_deferrals(morning.monkeypatch)

    (left,) = dispatch(morning, "09:00", "10:00")

    assert left <= "09:06"
    assert regular_email().forecast_kind == "current"


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("send_time", ["09:00", "09:30"])
def test_a_forecast_that_nobody_calculates_after_a_cleared_refusal_does_not_hold_the_email(
    morning: Morning, send_time: str
) -> None:
    held_before(morning)
    ReminderSchedule.objects.update(send_time=time.fromisoformat(send_time))
    morning.now = at("08:30")
    incident = refuse_account(morning.now)
    _, admin = verified_admin()
    assert dispatch(morning, "08:40", "08:55") == []
    morning.now = at("08:56")
    assert resolve_weather_incident(
        Platform(admin),
        incident.pk,
        expected_generation=incident.generation,
        evidence_kind="provider_clarification",
        evidence_at=morning.now,
        evidence_reference="Ticket 18",
        remedy_note="Provider confirmed access restored.",
    )
    assert (morning.job().status, morning.job().available_at) == ("retry", at("09:25"))

    left = [clock for moment in clocks("08:56", "09:40") for clock in mails(moment)]

    assert left == [send_time]
    assert regular_email().forecast_kind == "current"


def test_a_dispatcher_that_returns_after_the_wait_sends_at_once(morning: Morning) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)
    assert dispatch(morning, "08:40", "08:58") == []
    reset_deferrals(morning.monkeypatch)

    assert dispatch(morning, "09:14", "10:30") == ["09:14"]

    assert "Sent late (due at 09:00)." in str(mail.outbox[0].body)


@pytest.mark.parametrize(
    ("saved", "told"), [("08:58", [True]), ("09:05", [False, True])], ids=["before", "after"]
)
def test_an_outage_saved_around_nine_reaches_the_plant(
    morning: Morning, saved: str, told: list[bool]
) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)

    def outage(moment: datetime) -> None:
        if moment == at(saved):
            stop = morning.outage(at("00:00"), None)
            assert stop.revisions.get().created_at == at(saved)
        quiet(moment)

    left = dispatch(morning, "08:40", "10:20", each=outage)

    assert left[0] <= "09:06"
    assert ["recorded full outage" in str(message.body) for message in mail.outbox] == told
    assert regular_email().tomorrow_update_status == ""


@pytest.mark.parametrize(("last", "released"), [("09:30", "09:31"), ("09:45", "18:00")])
@pytest.mark.parametrize("refused", [False, True])
def test_the_day_of_the_change_and_the_next_bring_one_email_each(
    morning: Morning, last: str, released: str, refused: bool
) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)
    refusals = iter([True] * refused)

    def reply(_: EmailMessage) -> None:
        if next(refusals, False):
            raise NotSentError

    with replying(reply) as sent:
        with morning.monkeypatch.context() as old:
            ReminderSchedule.objects.update(send_time=time(9, 30))
            old.setattr(send_window, "REGULAR_WAIT", 25 * MINUTE)
            left = dispatch(morning, "08:40", last)
        ReminderSchedule.objects.update(send_time=DEFAULT_SEND_TIME)
        planned = todays_email()
        left += dispatch(morning, released, f"{int(released[:2]) + 1}:00")
        assert todays_email() == planned
        assert planned.scheduled_for == at("09:30")
        assert len(sent) == len(left) == 1

        tomorrow = dispatch(morning, "08:59", "09:30", day=TOMORROW)

    assert (tomorrow, len(sent)) == (["09:00"], 2)


def test_an_afternoon_email_leaves_at_its_minute_while_late_weather_is_looked_for(
    morning: Morning,
) -> None:
    ReminderSchedule.objects.update(send_time=time(14))
    held_before(morning)
    icon_arrives(morning, NEVER)

    assert dispatch(morning, "08:40", "09:30") == []
    assert dispatch(morning, "13:50", "14:30") == ["14:00"]


def test_every_plant_gets_its_email_at_nine(morning: Morning) -> None:
    other = plant_at_the_same_point(morning)
    administrator = Membership.objects.get(
        tenant=other.region.tenant, role=WorkspaceRole.ADMIN
    ).user
    configure_reminders(
        WorkspaceMember(administrator),
        other.region.tenant_id,
        other.region_id,
        expected_member_set=member_set(other.region.tenant_id),
        language="en",
        enabled=True,
        recipients=["other@example.com"],
        now=REFERENCE - 4 * DAY,
    )
    held_before(morning)
    icon_arrives(morning, NEVER)

    assert dispatch(morning, "08:40", "09:20") == ["09:00", "09:00"]

    assert sorted(message.recipients() for message in mail.outbox) == [
        ["forecast@example.com"],
        ["other@example.com"],
    ]


@pytest.mark.parametrize(
    ("phase", "due", "waits"),
    [
        ("window", "09:03", True),
        ("window", "09:07", False),
        ("catch_up", "09:03", True),
        ("catch_up", "09:25", False),
    ],
)
def test_without_a_forecast_of_this_morning_the_email_waits_for_one_due_by_six_past_nine(
    morning: Morning, phase: str, due: str, waits: bool
) -> None:
    morning.cycle(at("08:40"), deliver=False)
    morning.cycle(at("09:00"), deliver=False)
    MethodSlotJob.objects.update(phase=phase, available_at=at(due))

    assert method_waiting(todays_email(), morning.plant.pk, at("09:01")) is waits


def test_a_look_for_late_weather_that_is_due_holds_only_an_update(morning: Morning) -> None:
    held_before(morning)
    icon_arrives(morning, NEVER)
    assert dispatch(morning, "08:40", "08:58") == []
    morning.now = at("09:25")
    enqueue_due(morning.now)
    update = todays_email()
    update.gate, update.target_date, update.cutoff_at = "sale", TOMORROW, at("12:25")
    update.preparation_deadline = at("09:40")

    assert morning.job().available_at == morning.now
    assert method_waiting(update, morning.plant.pk, morning.now)
    assert process_notification(update.pk, morning.now)


@pytest.mark.parametrize("day", [date(2027, 3, 28), date(2027, 7, 1), date(2027, 10, 31)])
def test_the_email_of_a_plant_abroad_leaves_at_nine_of_its_own_time(day: date) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    slot = regular_slot(day, "Europe/Berlin", DEFAULT_SEND_TIME)
    assert slot == datetime.combine(day, time(9), berlin)
    assert regular_deadline(slot) - slot == timedelta(minutes=6)


LATER = "open-blend-v99"
# Of the panels' power in service, so that an hour's MW names the version and the outage.
SHARE = {VERSION: 0.5, LATER: 0.6}


@pytest.fixture
def later_schema(morning: Morning) -> Iterator[None]:
    """The later release's migration has let its version in."""
    constraint = next(
        rule for rule in MethodIssue._meta.constraints if rule.name == "methodissue_version_chk"
    )
    with connection.schema_editor() as editor:
        editor.remove_constraint(MethodIssue, constraint)
    yield
    with connection.cursor() as cursor:
        cursor.execute("TRUNCATE plants_methodissue CASCADE")
    with connection.schema_editor() as editor:
        editor.add_constraint(MethodIssue, constraint)


def _by_panels(morning: Morning) -> None:
    fake = issue.forecast

    def forecast(version: str, inputs: MethodInput) -> MethodOutput:
        output = fake(version, inputs)
        days = []
        for day in output.days:
            facts = [fact for fact in inputs.plant.facts_by_date if fact.first_day <= day.day]
            power = SHARE[version] * facts[-1].dc_mw
            hours = (replace(hour, power_mw=min(hour.power_mw or 0, power)) for hour in day.hours)
            days.append(replace(day, hours=tuple(hours)))
        return replace(output, days=tuple(days))

    morning.monkeypatch.setattr(issue, "forecast", forecast)
    morning.monkeypatch.setattr(issue, "VERSIONS", {VERSION: forecast})


@contextmanager
def _later_release(morning: Morning) -> Iterator[None]:
    with morning.monkeypatch.context() as patch:
        issue_only_by(patch, LATER)
        patch.setattr(issue, "VERSIONS", {LATER: issue.forecast})
        yield


def _page(morning: Morning) -> dict[str, Any]:
    client = Client()
    client.force_login(morning.system.member)
    plant = morning.plant
    answer = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert answer.status_code == 200
    page: dict[str, Any] = answer.json()
    return page


def _shown_mwh(morning: Morning) -> float:
    return float(_page(morning)["result"]["energy_mwh"])


def _energy(row: MethodIssue | MethodIssueVersion) -> float:
    assert row.payloads is not None
    return float(row.payloads["60"]["energy_mwh"])


def _mails() -> list[NotificationDelivery]:
    return list(NotificationDelivery.objects.filter(status="sent").order_by("sent_at"))


@pytest.mark.usefixtures("later_schema")
def test_the_release_before_shows_and_mails_the_stored_forecast_and_lowers_it_for_an_outage(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    held_before(morning)
    _by_panels(morning)
    morning.cycle(REFERENCE - DAY)
    with _later_release(morning):
        assert dispatch(morning, "08:40", "08:55") == []
    newest = morning.rows().get(target_date=TOMORROW, slot_at=REFERENCE)
    assert newest.version == LATER

    assert dispatch(morning, "08:56", "10:30") == ["09:00"]

    (mailed,) = _mails()
    assert mailed.method_issue == newest
    assert _shown_everywhere(morning.plant, morning.now) == {newest.pk}
    assert not MethodIssueVersion.objects.exists()
    assert _shown_mwh(morning) == pytest.approx(_energy(newest))

    morning.now = at("10:31")
    morning.outage(at("00:00"), None, panels_mw=30.0)
    assert len(dispatch(morning, "10:32", "12:00")) == 1

    updated = MethodIssueVersion.objects.get(issue=newest)
    assert updated.payloads["60"]["model_version"] == VERSION
    assert f"version={LATER} reason=unknown_version:{LATER}" in caplog.text
    assert 0 < _energy(updated) < _energy(newest)
    assert _mails()[-1].method_issue_version == updated
    assert _shown_mwh(morning) == pytest.approx(_energy(updated))


@pytest.mark.usefixtures("later_schema")
def test_figures_that_replaced_a_later_release_follow_the_record(morning: Morning) -> None:
    held_before(morning)
    _by_panels(morning)
    with _later_release(morning):
        assert dispatch(morning, "08:40", "08:55") == []
    newest = morning.rows().get(target_date=TOMORROW, slot_at=REFERENCE)
    morning.now = at("10:31")
    morning.outage(at("00:00"), None, panels_mw=30.0)
    dispatch(morning, "10:32", "10:45")
    lowered = newest.versions.get()
    assert lowered.payloads["60"]["model_version"] == VERSION

    morning.monkeypatch.setitem(SHARE, VERSION, 0.4)  # what the shorter record now gives
    morning.now = at("10:46")
    morning.outage(at("00:00", TODAY - DAY), at("00:00"))
    dispatch(morning, "10:47", "11:15")

    followed = newest.versions.latest("version_number")
    assert followed.payloads["60"]["model_version"] == VERSION
    assert _energy(followed) < _energy(lowered)


@pytest.mark.usefixtures("later_schema")
def test_only_a_change_of_the_day_itself_takes_the_figures_of_a_later_release_away(
    morning: Morning,
) -> None:
    held_before(morning)
    _by_panels(morning)
    with _later_release(morning):
        assert dispatch(morning, "08:40", "08:55") == []
    newest = morning.rows().get(target_date=TOMORROW, slot_at=REFERENCE)
    assert dispatch(morning, "08:56", "09:05") == ["09:00"]

    morning.now = at("10:31")
    held = capacity_rows(newest.capacity)
    fewer = replace(held[-1], entry=len(held) + 1, first_day=AFTER, dc_capacity_mw=30.0)
    enrol_capacity(morning.plant, morning.system.admin, morning.now, (*held, fewer))
    Plant.objects.filter(pk=morning.plant.pk).update(forecast_updates_dirty_since=morning.now)
    assert dispatch(morning, "10:32", "10:45") == []
    morning.now = at("10:46")
    morning.outage(at("00:00", TODAY - DAY), at("00:00"))
    assert dispatch(morning, "10:47", "11:15") == []
    kept = [(row.payloads, row.steps) for row in newest.versions.all()]
    assert kept == [(newest.payloads, newest.steps)] * 2
    day_after = MethodIssueVersion.objects.filter(issue__target_date=AFTER).latest("pk")
    assert day_after.payloads["60"]["model_version"] == VERSION

    morning.now = at("11:16")
    wrong = morning.outage(at("00:00"), None, panels_mw=20.0)
    assert len(dispatch(morning, "11:17", "11:45")) == 1
    assert _shown_mwh(morning) < _energy(newest)

    morning.now = at("11:46")
    finish_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        incident_id=wrong.pk,
        expected_revision=wrong.revision,
        cancel=True,
    )
    assert len(dispatch(morning, "11:47", "12:15")) == 1
    assert _shown_mwh(morning) == pytest.approx(_energy(newest))


@pytest.mark.usefixtures("later_schema")
@pytest.mark.parametrize(
    ("record", "left"),
    [({"record_days": 13}, []), ({"record_days": 14}, ["09:00"]), ({}, ["09:00"])],
)
def test_the_mail_waits_for_enough_record_days_also_with_a_later_release(
    morning: Morning, record: dict[str, int], left: list[str]
) -> None:
    held_before(morning)
    with _later_release(morning):
        assert dispatch(morning, "08:40", "08:55") == []
    for row in morning.rows():
        assert row.version == LATER
        stored_again(row, diagnostics={"method": record})

    assert has_settled_forecast(morning.plant.pk, at("08:56")) is bool(left)
    assert dispatch(morning, "08:56", "09:10") == left
    assert _page(morning)["provisional_record_days"] == (None if left else 13)


def _shown_everywhere(plant: Plant, now: datetime) -> set[int]:
    """The forecast of tomorrow in the mail, Comparison, the update search and the overviews."""
    identity = forward_identity(plant.pk, TOMORROW, now)
    assert identity is not None
    newest_first = ("-slot_at", "-issued_at")
    updatable = eligible_live_issues(plant, today=TODAY).filter(target_date=TOMORROW)
    ready = Plant.objects.annotate(
        newest=issued_as_the_plant_is_now(now)
        .filter(target_date=TOMORROW)
        .order_by(*newest_first)
        .values("pk")[:1]
    )
    return {
        identity.issue.pk,
        day_ahead_issues(plant.pk, {TOMORROW: now})[TOMORROW].pk,
        updatable.order_by(*newest_first)[0].pk,
        issue_keys(plant).filter(target_date=TOMORROW).order_by(*newest_first)[0].pk,
        ready.get(pk=plant.pk).newest,
    }
