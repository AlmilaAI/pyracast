from datetime import datetime
from html import unescape
from typing import Any
from uuid import uuid4

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, connection, transaction

from pyracast.notifications import preparation, update_causes
from pyracast.notifications.mail_changes import UpdateCause
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.plants.models import ForecastUpdateState, MethodIssue, Plant
from tests.support.invariants import stored_again
from tests.support.mail_day import DAY, Step, at, choose, day_of, earlier_forecast, look
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import capacity_of
from tests.support.notifications import SLOT
from tests.support.plant_operations import add_capacity_row
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.updated_forecast_mail import (
    MINUTE,
    YESTERDAY,
    Morning,
    lowered_version,
    on_record_days,
    worked_into,
)
from tests.support.updated_forecast_mail import morning as morning

LATER = at("18:00", TOMORROW)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("application_role"),
]


def today(m: Morning, moment: datetime, power: float = 50) -> MethodIssue:
    return issue(m.facts, TODAY, moment, power, daylight_hours=(8, 17))


def begin(m: Morning, updates: str = "day", send_time: str | None = None, **choices: Any) -> None:
    m.configure(at("08:00"), updates=updates, **choices)
    if send_time:
        choose(m, "08:01", send_time)
    today(m, SLOT - 20 * MINUTE)
    m.publish(SLOT - 20 * MINUTE)


def said(message: EmailMultiAlternatives) -> list[str]:
    """The paragraph above the plant's name, the same in both bodies."""
    lines = str(message.body).split("\n\n")[0].splitlines()
    assert "<br>".join(lines) in unescape(str(message.alternatives[0][0]))
    return lines


def last() -> EmailMultiAlternatives:
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    return message


@pytest.mark.parametrize(
    ("since", "until", "hours", "followed"),
    [
        (at("14:00"), at("19:00"), "today 15:00\u201317:00", {"day"}),
        (
            at("08:00", TOMORROW),
            at("10:00", TOMORROW),
            "tomorrow 09:00\u201310:00",
            {"day", "plan"},
        ),
        (at("14:00"), None, "today 15:00\u201317:00, tomorrow 09:00\u201311:00", {"day", "plan"}),
        (at("14:00"), at("16:00"), "", set()),
        (at("09:00"), at("13:00"), "", set()),
    ],
)
@pytest.mark.parametrize("updates", ["none", "plan", "day"])
def test_an_outage_is_mailed_for_the_days_the_firm_follows(
    morning: Morning,
    updates: str,
    since: datetime,
    until: datetime | None,
    hours: str,
    followed: set[str],
) -> None:
    m = morning
    begin(m, updates)

    left = day_of(
        m, steps={"14:00": lambda: m.outage(at("14:00"), since=since, until=until, title="Secret")}
    )

    assert left == ["09:00", *(["14:15"] if updates in followed else [])]
    if len(left) == 2:
        lead, *details = said(last())
        assert details == ["Reason: the outage record changed.", f"Changed hours: {hours}."]
        same = "tomorrow" not in hours
        assert ("Tomorrow is unchanged." in lead) is same
        assert ("tomorrow unchanged" in last().subject) is same
        assert "replaces the 09:00 email." in lead
        assert f"?date={TODAY if same else TOMORROW}" in str(last().body)


@pytest.mark.parametrize(
    ("clock", "expected"), [("15:26", ["15:41"]), ("19:45", ["19:54"]), ("20:05", [])]
)
def test_an_evening_change_is_mailed_until_20_for_who_follows_the_day(
    morning: Morning, clock: str, expected: list[str]
) -> None:
    m = morning
    begin(m)
    steps: dict[str, Step] = {
        clock: lambda: m.outage(at(clock), since=TOMORROW, until=LATER),
        "19:54": lambda: None,
    }

    assert day_of(m, steps=steps) == ["09:00", *expected]


def test_who_follows_the_plan_hears_nothing_in_the_evening(morning: Morning) -> None:
    m = morning
    begin(m, "plan")

    assert day_of(m, steps={"15:26": lambda: m.outage(at("15:26"))}) == ["09:00"]
    assert Delivery.objects.count() == 1


def test_weather_and_an_outage_together_are_one_email_and_each_window_takes_one_weather_change(
    morning: Morning,
) -> None:
    m = morning
    begin(m)

    def both() -> None:
        m.publish(at("12:40"), 40)
        m.outage(at("12:40"), since=at("12:00"), until=at("18:00"))

    steps: dict[str, Step] = {
        "12:40": both,
        "12:55": lambda: None,
        "14:00": lambda: today(m, at("14:00"), 30),
        "15:40": lambda: today(m, at("15:40"), 30),
    }

    assert day_of(m, steps=steps, last="15:35") == ["09:00", "12:55"]

    _, reason, hours = said(last())
    assert reason == "Reason: the outage record changed, the weather forecast was renewed."
    assert hours == "Changed hours: today 13:00\u201317:00, tomorrow 09:00\u201311:00."


@pytest.mark.parametrize(
    ("updates", "expected"),
    [("plan", ["09:00", "09:31", "12:30"]), ("day", ["09:00", "09:31", "10:10", "12:30"])],
)
def test_an_outage_leaves_who_follows_the_day_its_weather_update(
    morning: Morning, updates: str, expected: list[str]
) -> None:
    m = morning
    begin(m, updates)

    def stop() -> None:
        m.outage(at("09:16"), since=at("14:00"), until=at("10:00", TOMORROW))
        Plant.objects.update(forecast_updates_dirty_since=None)

    steps: dict[str, Step] = {
        "09:16": stop,
        "09:55": lambda: m.publish(at("09:55"), 40),
        "11:00": lambda: m.publish(at("11:00"), 30),
    }

    assert day_of(m, steps=steps) == expected


def test_hours_ahead_are_compared_also_after_a_day_without_a_total(morning: Morning) -> None:
    m = morning
    m.configure(at("08:00"), updates="day")
    row = today(m, SLOT - 20 * MINUTE)
    assert row.payloads
    payload = row.payloads["60"]
    payload["intervals"][8].update(energy_mwh=None, complete=False)
    payload.update(energy_mwh=None, complete=False)
    payload["daylight"].update(energy_mwh=None, coverage_fraction=0.9, complete=False)
    stored_again(row)
    m.publish(SLOT - 20 * MINUTE)

    left = day_of(m, steps={"13:00": lambda: today(m, at("13:00"), 39)})

    assert left == ["09:00", "13:15"]
    assert said(last())[2] == "Changed hours: today 14:00\u201317:00."


def test_a_new_forecast_of_today_alone_is_mailed_from_three_percent(morning: Morning) -> None:
    m = morning
    begin(m)
    steps: dict[str, Step] = {
        "10:00": lambda: today(m, at("10:00"), 48),
        "13:00": lambda: today(m, at("13:00"), 43),
    }

    assert day_of(m, steps=steps) == ["09:00", "13:15"]

    assert said(last()) == [
        "Today's forecast was updated and replaces the 09:00 email. Tomorrow is unchanged.",
        "Reason: the weather forecast was renewed.",
        "Changed hours: today 14:00\u201317:00.",
    ]


def test_the_hours_ahead_are_measured_against_the_whole_day(morning: Morning) -> None:
    m = morning
    begin(m)

    # Of 9 hours three are ahead: 7 % of each is 2.3 % of the day and under the hourly limit.
    assert day_of(m, steps={"12:35": lambda: today(m, at("12:35"), 46.5)}) == ["09:00"]


@pytest.mark.parametrize(("power", "expected"), [(40, []), (39.99, ["14:15"])])
def test_new_weather_alone_moves_an_hour_of_today_only_beyond_a_fifth(
    morning: Morning, power: float, expected: list[str]
) -> None:
    m = morning
    begin(m)

    # One hour of nine is ahead: a fifth of it is 2.2 % of the day.
    left = day_of(m, steps={"14:00": lambda: today(m, at("14:00"), power)})

    assert left == ["09:00", *expected]


@pytest.mark.parametrize(("until", "expected"), [(None, []), (at("00:00"), ["14:15"])])
def test_a_tenth_of_an_hour_is_mailed_when_the_outage_changed_and_not_when_it_was_renamed(
    morning: Morning, until: datetime | None, expected: list[str]
) -> None:
    m = morning
    begin(m)
    effect = "reduced_capacity"
    outage = m.outage(at("08:45"), effect=effect, since=YESTERDAY)
    worked_into(today(m, at("08:45")), outage)
    worked_into(m.publish(at("08:45")), outage)

    def edited() -> None:
        row = m.outage(
            at("14:00"),
            previous=outage,
            effect=effect,
            title="Feeder 2",
            since=YESTERDAY,
            until=until,
        )
        worked_into(today(m, at("14:00"), 45), row)
        worked_into(m.publish(at("14:00")), row)

    assert day_of(m, steps={"14:00": edited}) == ["09:00", *expected]


def test_an_update_that_waits_for_the_day_stays_back_after_the_firm_ends_it(
    morning: Morning,
) -> None:
    m = morning
    begin(m)
    steps: dict[str, Step] = {
        "16:00": lambda: m.outage(at("16:00"), since=TOMORROW, until=LATER),
        "16:05": lambda: choose(m, "16:05", updates="plan"),
    }

    assert day_of(m, steps=steps) == ["09:00"]


@pytest.mark.parametrize("updates", ["none", "plan"])
def test_an_unfinished_evening_email_is_completed_once(morning: Morning, updates: str) -> None:
    m = morning
    choose(m, "08:00", "16:00", updates)
    m.publish(SLOT - 20 * MINUTE, partial=True)
    steps: dict[str, Step] = {
        "16:40": lambda: m.publish(at("16:40"), 40),
        "17:35": lambda: m.outage(at("17:35"), since=TOMORROW, until=LATER),
    }

    assert day_of(m, steps=steps) == ["16:00", "16:55"]

    assert "a new email follows by 19:55" in str(mail.outbox[0].body)
    lead, *details = said(last())
    assert "replaces the 16:00 email." in lead
    assert details == [
        "Reason: the forecast is complete.",
        "Changed hours: tomorrow 09:00\u201311:00.",
    ]


def test_a_new_send_time_does_not_cost_the_completion_that_an_email_named(
    morning: Morning,
) -> None:
    m = morning
    choose(m, "08:00", "16:00", "none")
    m.publish(SLOT - 20 * MINUTE, partial=True)
    steps: dict[str, Step] = {
        "16:10": lambda: choose(m, "16:10", "09:00"),
        "16:40": lambda: m.publish(at("16:40"), 40),
    }

    assert day_of(m, steps=steps) == ["16:00", "16:55"]


@pytest.mark.parametrize("updates", ["none", "plan"])
def test_a_morning_email_is_completed_until_the_plan_is_due_as_it_says(
    morning: Morning, updates: str
) -> None:
    m = morning
    choose(m, "08:00", updates=updates)
    m.publish(SLOT - 20 * MINUTE, partial=True)

    assert day_of(m, steps={"16:40": lambda: m.publish(at("16:40"), 40)}) == ["09:00"]
    assert "a new email follows by 15:25" in str(mail.outbox[0].body)


def test_the_first_figures_name_no_changed_hours(morning: Morning) -> None:
    m = morning
    choose(m, "08:00")
    earlier_forecast(m)

    assert day_of(m, steps={"10:00": lambda: m.publish(at("10:00"))}) == ["09:00", "10:15"]

    assert said(last())[1:] == ["Reason: the forecast is complete."]


def test_an_email_that_starts_in_the_evening_leaves_once_its_forecast_settles(
    morning: Morning,
) -> None:
    m = morning
    choose(m, "08:00", "16:00")

    assert day_of(m, steps={"17:10": lambda: m.publish(at("17:10"))}) == ["17:10"]


@pytest.mark.parametrize(
    ("changed", "cause"),
    [
        ("capacity_record", "the capacity record changed"),
        ("outage_record", "the outage record changed"),
    ],
)
def test_a_recalculation_names_the_record_behind_it(
    morning: Morning, changed: str, cause: str
) -> None:
    m = morning
    begin(m, "plan")
    row = MethodIssue.objects.get(target_date=TOMORROW)

    left = day_of(m, steps={"10:00": lambda: lowered_version(row, at("10:00"), reason=changed)})

    assert left == ["09:00", "10:15"]
    assert said(last())[1:] == [
        f"Reason: {cause}.",
        "Changed hours: tomorrow 09:00\u201311:00.",
    ]


def test_one_recalculation_names_both_records_behind_it(morning: Morning) -> None:
    m = morning
    begin(m, "plan")
    row = MethodIssue.objects.get(target_date=TOMORROW)

    def recalculated() -> None:
        added = add_capacity_row(
            m.system,
            m.facts.plant,
            first_day=str(TODAY),
            export_limit_mw=100,
            dc_capacity_mw=90,
            inverter_station_count=28,
        )
        assert added.status_code == 200, added.content
        version = lowered_version(row, at("10:00"), reason="outage_record")
        stored_again(version, capacity=capacity_of(m.facts.plant))
        Plant.objects.update(forecast_updates_dirty_since=None)
        ForecastUpdateState.objects.filter(plant_id=m.facts.plant_id).delete()

    assert day_of(m, steps={"10:00": recalculated}) == ["09:00", "10:15"]

    assert said(last())[1] == ("Reason: the outage record changed, the capacity record changed.")


def test_the_top_of_an_update_reads_in_turkish(morning: Morning) -> None:
    m = morning
    begin(m, language="tr")

    day_of(m, steps={"14:00": lambda: m.outage(at("14:00"), since=at("14:00"), until=at("19:00"))})

    assert said(last()) == [
        "Bugünün tahmini güncellendi; 09:00 e-postasının yerine geçer. Yarın aynı.",  # noqa: RUF001 -- Turkish copy.
        "Neden: kesinti kaydı değişti.",  # noqa: RUF001 -- Turkish copy.
        "Değişen saatler: bugün 15:00\u201317:00.",
    ]
    assert "bugünün tahmini güncellendi, yarın aynı" in last().subject  # noqa: RUF001 -- Turkish copy.


def test_after_an_uncertain_email_the_update_does_not_claim_that_one_arrived(
    morning: Morning,
) -> None:
    m = morning
    begin(m)
    assert look(m, SLOT) == ["09:00"]
    Delivery.objects.update(status="uncertain", sent_at=None)

    day_of(m, "10:00", steps={"14:00": lambda: m.outage(at("14:00"), until=at("19:00"))})

    assert said(last())[0] == (
        "Today's forecast was updated. If you received the 09:00 email, use this one instead. "
        "Tomorrow is unchanged."
    )


@pytest.mark.parametrize("refused", [locked, revoked])
def test_an_update_leaves_on_time_without_a_reason_that_cannot_be_read(
    morning: Morning, refused: Any
) -> None:
    m = morning
    begin(m)

    def unreadable(*_: object) -> tuple[UpdateCause, ...]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM regions_auditevent LIMIT 1")
        return (UpdateCause.WEATHER,)

    m.patch.setattr(update_causes, "_update_causes", unreadable)
    assert look(m, SLOT) == ["09:00"]
    m.outage(at("14:00"), since=at("14:00"), until=at("19:00"))
    look(m, at("14:00"))
    Plant.objects.update(forecast_updates_dirty_since=None)

    with refused("regions_auditevent"):
        assert look(m, at("14:15")) == ["14:15"]

    assert said(last())[1:] == ["Changed hours: today 15:00\u201317:00."]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("sent", "The forecast was updated and replaces the 09:00 email."),
        (
            "uncertain",
            "The forecast was updated. If you received the 09:00 email, use this one instead.",
        ),
    ],
)
def test_an_update_leaves_without_hours_that_cannot_be_compared(
    morning: Morning, status: str, expected: str
) -> None:
    m = morning
    begin(m)
    assert look(m, SLOT) == ["09:00"]
    if status == "uncertain":
        Delivery.objects.update(status=status, sent_at=None)

    def fails(*_: object) -> None:
        raise ValueError("damaged")

    m.patch.setattr(preparation, "changed_hours", fails)

    assert day_of(m, "10:00", steps={"14:00": lambda: m.outage(at("14:00"))}) == ["14:15"]

    lead, *details = said(last())
    assert lead == expected
    assert details == ["Reason: the outage record changed."]


@pytest.mark.parametrize("until", [at("19:00"), None])
def test_an_email_without_today_is_followed_for_tomorrow_alone(
    morning: Morning, until: datetime | None
) -> None:
    m = morning
    choose(m, "08:00", updates="day")
    m.publish(SLOT - 20 * MINUTE)

    left = day_of(m, steps={"14:00": lambda: m.outage(at("14:00"), until=until)})

    assert left == ["09:00", *([] if until else ["14:15"])]


def test_a_day_that_turns_provisional_is_neither_followed_nor_named(morning: Morning) -> None:
    m = morning
    m.configure(at("08:00"), updates="day")
    row = on_record_days(today(m, SLOT - 20 * MINUTE), 14)
    m.publish(SLOT - 20 * MINUTE)

    def turn() -> None:
        stored_again(lowered_version(row, at("10:00")), diagnostics={"method": {"record_days": 13}})
        m.publish(at("10:00"), 40)

    assert day_of(m, steps={"10:00": turn}) == ["09:00", "10:15"]

    assert said(last())[1:] == [
        "Reason: the weather forecast was renewed.",
        "Changed hours: tomorrow 09:00\u201311:00.",
    ]


def test_today_is_compared_with_the_last_email_that_carried_it(morning: Morning) -> None:
    m = morning
    m.configure(at("08:00"), updates="day")
    row = on_record_days(today(m, SLOT - 20 * MINUTE), 14)
    m.publish(SLOT - 20 * MINUTE)

    def turn() -> None:
        stored_again(lowered_version(row, at("10:00")), diagnostics={"method": {"record_days": 13}})
        m.publish(at("10:00"), 40)

    steps: dict[str, Step] = {
        "10:00": turn,
        "12:40": lambda: on_record_days(today(m, at("12:40")), 14),
        "14:00": lambda: m.outage(at("14:00"), since=at("16:00"), until=at("19:00")),
    }

    assert day_of(m, steps=steps) == ["09:00", "10:15", "14:15"]

    lead, *details = said(last())
    assert lead.endswith("replaces the 10:15 email. Tomorrow is unchanged.")
    assert details == [
        "Reason: the outage record changed, the weather forecast was renewed.",
        "Changed hours: today 16:00\u201317:00.",
    ]


def test_the_database_refuses_an_update_that_follows_one_of_a_later_window(
    morning: Morning,
) -> None:
    m = morning
    begin(m)
    day_of(m, steps={"15:30": lambda: m.outage(at("15:30"), since=TOMORROW, until=LATER)})
    evening = Delivery.objects.get(gate="day", status="sent")

    for gate in ("sale", "plan"):
        follower = Delivery.objects.get(pk=evening.pk)
        follower.pk, follower.gate, follower.predecessor = None, gate, evening
        follower.message_token = uuid4()
        with (
            pytest.raises(IntegrityError, match="Invalid predecessor"),
            transaction.atomic(),
        ):
            follower.save(force_insert=True)


def test_a_new_forecast_names_the_records_worked_into_it(morning: Morning) -> None:
    m = morning
    begin(m, "plan")

    def renewed() -> None:
        partial = m.outage(at("10:00"), effect="reduced_capacity")
        added = add_capacity_row(
            m.system,
            m.facts.plant,
            first_day=str(TODAY),
            export_limit_mw=100,
            dc_capacity_mw=90,
            inverter_station_count=28,
        )
        assert added.status_code == 200, added.content
        worked_into(m.publish(at("10:00"), 40), partial)

    assert day_of(m, steps={"10:00": renewed}) == ["09:00", "10:15"]

    assert said(last())[1] == (
        "Reason: the outage record changed, the capacity record changed, "
        "the weather forecast was renewed."
    )


def test_yesterdays_email_is_no_basis_for_today(morning: Morning) -> None:
    m = morning
    begin(m)
    issue(m.facts, TODAY, SLOT - DAY, 10)

    assert day_of(m) == ["09:00"]
