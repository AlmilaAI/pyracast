from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.incidents.models import PlantIncident
from pyracast.local_time import local_day_bounds
from pyracast.notifications.models import NotificationDelivery
from tests.support.mail_day import at, day_of
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import SLOT
from tests.support.production_changes import edit, write
from tests.support.updated_forecast_mail import MINUTE, Morning, mail_plant, on_record_days
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

NOBODY_WRITES = {
    "email": "none",
    "leaves_at": None,
    "files_plan": True,
    "all_day_reaches": False,
    "misses_open_hours": False,
}


def plant_path(m: Morning) -> str:
    system = m.system
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{m.facts.plant_id}/"


def signed_in(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def stop(since: datetime, until: datetime | None) -> dict[str, Any]:
    return {
        "kind": "grid",
        "title": "",
        "notes": "",
        "starts_at": since.isoformat(),
        "ends_at": until and until.isoformat(),
        "effect": "plant_stopped",
        "stations_out": [],
        "available_dc_mw": None,
    }


TOMORROWS_STOP = stop(at("08:00", TOMORROW), at("18:00", TOMORROW))


def enter(m: Morning, moment: datetime, outage: dict[str, Any]) -> dict[str, Any]:
    m.at(moment)
    answer = signed_in(m.system.member).post(
        plant_path(m) + "outages/", outage, content_type="application/json"
    )
    assert answer.status_code == 201, answer.content
    return dict(answer.json())


def begin(m: Morning, **choices: Any) -> None:
    m.configure(at("08:00"), **choices)
    issue(m.facts, TODAY, SLOT - 20 * MINUTE, 50, daylight_hours=(8, 17))
    m.publish(SLOT - 20 * MINUTE)


def update_by(clock: str, *, misses_open_hours: bool = False) -> dict[str, Any]:
    return {
        **NOBODY_WRITES,
        "email": "update",
        "leaves_at": clock,
        "misses_open_hours": misses_open_hours,
    }


TELL = NOBODY_WRITES
TELL_OR_FOLLOW_THE_DAY = {**NOBODY_WRITES, "all_day_reaches": True}


@pytest.mark.parametrize(
    ("updates", "clock", "expected"),
    [
        ("none", "11:00", TELL_OR_FOLLOW_THE_DAY),
        ("none", "15:24", TELL_OR_FOLLOW_THE_DAY),
        ("none", "15:26", TELL_OR_FOLLOW_THE_DAY),
        ("none", "20:00", TELL),
        ("plan", "11:00", update_by("12:25")),
        ("plan", "12:21", update_by("15:25")),
        ("plan", "15:19", update_by("15:25")),
        ("plan", "15:24", TELL_OR_FOLLOW_THE_DAY),
        ("plan", "15:26", TELL_OR_FOLLOW_THE_DAY),
        ("plan", "20:00", TELL),
        ("day", "11:00", update_by("12:25")),
        ("day", "15:24", update_by("19:55")),
        ("day", "15:26", update_by("19:55")),
        ("day", "20:00", TELL),
    ],
)
def test_the_receipt_of_an_outage_says_what_email_follows_and_that_email_leaves(
    morning: Morning, updates: str, clock: str, expected: dict[str, Any]
) -> None:
    m = morning
    begin(m, updates=updates)
    receipts: list[dict[str, Any]] = []

    left = day_of(m, steps={clock: lambda: receipts.append(enter(m, at(clock), TOMORROWS_STOP))})

    assert receipts[0]["change_follow_up"] == expected
    assert left[0] == "09:00"
    if expected["email"] == "update":
        assert len(left) == 2
        assert left[1] <= expected["leaves_at"]
    elif updates != "plan" or clock != "15:24":
        assert left == ["09:00"]


@pytest.mark.parametrize("some", [{"stations_back": [3]}, {}], ids=["some", "all"])
@pytest.mark.parametrize(
    ("clock", "expected"),
    [("11:00", update_by("12:25", misses_open_hours=True)), ("20:00", TELL)],
)
def test_a_station_back_from_tomorrow_says_what_email_follows(
    morning: Morning,
    some: dict[str, list[int]],
    clock: str,
    expected: dict[str, Any],
) -> None:
    m = morning
    begin(m, updates="plan")
    failed = {
        **stop(at("00:00"), None),
        "kind": "inverter",
        "effect": "stations_out",
        "stations_out": [3, 4],
    }
    recorded = enter(m, at("08:10"), failed)
    day_of(m, last=clock)

    m.at(at(clock))
    answer = signed_in(m.system.member).post(
        f"{plant_path(m)}outages/{recorded['id']}/resolve/",
        {"expected_revision": 1, "ends_at": at(clock).isoformat(), **some},
        content_type="application/json",
    )

    assert answer.status_code == 200, answer.content
    receipt = answer.json()
    assert receipt["change_follow_up"] == expected
    assert receipt["forecast_update"] == {
        "changed_days": 2,
        "first_date": TODAY.isoformat(),
        "last_date": TOMORROW.isoformat(),
    }


YESTERDAY = TODAY - timedelta(days=1)


@pytest.mark.parametrize(
    ("outage", "expected"),
    [
        (stop(at("09:00"), None), "zero"),
        (stop(at("09:00"), at("00:00", TOMORROW)), "unaffected"),
        (stop(at("09:00"), at("14:00", TOMORROW)), None),
        (stop(at("09:00"), at("10:00")), None),
        (TOMORROWS_STOP, None),
        ({**stop(at("09:00"), None), "effect": "unknown"}, None),
    ],
    ids=["open", "until tonight", "into tomorrow", "over", "planned", "unknown effect"],
)
def test_the_receipt_says_what_a_stop_going_on_makes_of_tomorrow(
    morning: Morning, outage: dict[str, Any], expected: str | None
) -> None:
    begin(morning)

    assert enter(morning, at("11:00"), outage)["tomorrow_forecast"] == expected


def test_a_stop_after_this_mornings_forecast_until_tonight_updates_no_day(morning: Morning) -> None:
    begin(morning)

    receipt = enter(morning, at("11:00"), stop(at("10:00"), at("00:00", TOMORROW)))

    assert receipt["tomorrow_forecast"] == "unaffected"
    assert receipt["forecast_update"] is None


def test_a_stop_the_forecast_had_learnt_from_names_the_update_alone(morning: Morning) -> None:
    begin(morning)

    receipt = enter(morning, at("11:00"), stop(at("10:00", YESTERDAY), at("00:00", TOMORROW)))

    assert receipt["tomorrow_forecast"] is None
    assert receipt["forecast_update"]["last_date"] >= TOMORROW.isoformat()


def test_a_receipt_names_no_figure_of_a_day_without_a_forecast(morning: Morning) -> None:
    m = morning
    m.configure(at("08:00"))
    issue(m.facts, TODAY, SLOT - 20 * MINUTE, 50, daylight_hours=(8, 17))

    receipt = enter(m, at("11:00"), stop(at("09:00"), None))

    assert receipt["change_follow_up"] is not None
    assert receipt["tomorrow_forecast"] is None


def test_a_stop_the_readings_end_at_once_leaves_tomorrow_alone(morning: Morning) -> None:
    m = morning
    begin(m)
    m.at(at("10:50"))
    produced = [edit(at(f"{hour:02}:00", YESTERDAY), 20.0) for hour in range(10, 15)]
    write(m.system, m.facts.plant, produced)

    receipt = enter(m, at("11:00"), stop(at("08:00", YESTERDAY), None))

    assert PlantIncident.objects.get(pk=receipt["id"]).ends_at == at("10:00", YESTERDAY)
    assert receipt["tomorrow_forecast"] is None


def test_a_switched_off_email_leaves_the_telling_to_the_person(morning: Morning) -> None:
    begin(morning, enabled=False)

    receipt = enter(morning, at("11:00"), TOMORROWS_STOP)

    assert receipt["change_follow_up"] == NOBODY_WRITES


@pytest.mark.parametrize(
    ("outage", "misses_open_hours"),
    [
        (TOMORROWS_STOP, False),
        # The 09:00 email leaves until 10:35 to trade: the hour from 11:00 is the first in time.
        (stop(at("11:00"), at("16:00")), False),
        (stop(at("10:00"), at("16:00")), True),
        (stop(at("02:00"), None), True),
        # Over before the first hour whose plan can still be corrected.
        (stop(at("02:00"), at("10:00")), False),
        # An unknown effect is named beside the forecast and changes no hour of it.
        ({**stop(at("02:00"), None), "effect": "unknown"}, False),
    ],
)
def test_before_the_daily_email_the_change_travels_with_it(
    morning: Morning, outage: dict[str, Any], misses_open_hours: bool
) -> None:
    begin(morning)

    receipt = enter(morning, at("08:50"), outage)

    assert receipt["change_follow_up"] == {
        **NOBODY_WRITES,
        "email": "regular",
        "leaves_at": "09:00",
        "misses_open_hours": misses_open_hours,
    }


def test_a_plant_without_a_plan_hears_of_no_hours_that_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = mail_plant(monkeypatch, small=True)
    begin(m)

    receipt = enter(m, at("08:50"), stop(at("02:00"), None))

    assert receipt["change_follow_up"] == {
        **NOBODY_WRITES,
        "email": "regular",
        "leaves_at": "09:00",
        "files_plan": False,
    }


def test_no_email_is_promised_before_the_first_settled_forecast(morning: Morning) -> None:
    m = morning
    m.configure(at("08:00"))
    issue(m.facts, TODAY, SLOT - 20 * MINUTE, 50, daylight_hours=(8, 17))
    on_record_days(m.publish(SLOT - 20 * MINUTE), 8)

    receipt = enter(m, at("08:50"), TOMORROWS_STOP)

    assert receipt["change_follow_up"] == NOBODY_WRITES
    assert day_of(m) == []


def test_without_an_email_that_left_today_no_update_is_promised(morning: Morning) -> None:
    begin(morning)

    receipt = enter(morning, at("11:00"), TOMORROWS_STOP)

    assert receipt["change_follow_up"] == NOBODY_WRITES


def test_a_plant_without_a_plan_is_not_offered_updates_throughout_the_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = mail_plant(monkeypatch, small=True)
    begin(m, updates="plan")
    day_of(m, last="16:00")

    receipt = enter(m, at("16:00"), TOMORROWS_STOP)

    assert receipt["change_follow_up"] == {**NOBODY_WRITES, "files_plan": False}


@pytest.mark.parametrize(
    ("updates", "since", "until", "expected"),
    [
        ("plan", at("13:00"), at("16:00"), TELL_OR_FOLLOW_THE_DAY),
        ("day", at("13:00"), at("16:00"), update_by("12:25")),
        # Hours that can no longer be traded once an update could leave reach no email.
        ("plan", at("11:00"), at("13:00"), TELL),
        ("day", at("11:00"), at("13:00"), TELL),
        ("day", at("11:00"), at("14:00"), update_by("12:25", misses_open_hours=True)),
        ("plan", at("11:00"), None, update_by("12:25", misses_open_hours=True)),
        # After sunset there is nothing to forecast.
        ("day", at("19:00"), at("23:00"), None),
        # Neither hours that are over nor days without a filed forecast concern anybody today.
        ("plan", at("07:00"), at("10:00"), None),
        ("day", at("07:00"), at("10:00"), None),
        ("plan", at("08:00", TOMORROW + timedelta(2)), at("12:00", TOMORROW + timedelta(2)), None),
    ],
)
def test_only_hours_still_to_come_today_or_tomorrow_ask_for_an_email(
    morning: Morning,
    updates: str,
    since: datetime,
    until: datetime | None,
    expected: dict[str, Any] | None,
) -> None:
    m = morning
    begin(m, updates=updates)
    day_of(m, last="11:00")

    receipt = enter(m, at("11:00"), stop(since, until))

    assert receipt["change_follow_up"] == expected


def test_hours_whose_trade_closes_while_the_update_waits_reach_no_email(morning: Morning) -> None:
    m = morning
    begin(m, updates="day")
    receipts: list[dict[str, Any]] = []

    left = day_of(
        m,
        steps={
            "11:20": lambda: receipts.append(enter(m, at("11:20"), stop(at("13:00"), at("14:00"))))
        },
    )

    assert receipts[0]["change_follow_up"] == TELL
    assert left == ["09:00"]


@pytest.mark.parametrize("updates", ["plan", "day"])
def test_an_outage_of_unknown_effect_moves_no_figure_and_so_no_update(
    morning: Morning, updates: str
) -> None:
    m = morning
    begin(m, updates=updates)
    receipts: list[dict[str, Any]] = []
    unknown = {**stop(at("10:00"), None), "effect": "unknown"}

    left = day_of(m, steps={"11:00": lambda: receipts.append(enter(m, at("11:00"), unknown))})

    assert receipts[0]["change_follow_up"] == TELL
    assert left == ["09:00"]


def test_todays_hours_reach_no_update_when_no_email_carried_today(morning: Morning) -> None:
    m = morning
    begin(m, updates="day")
    day_of(m, last="11:00")
    NotificationDelivery.objects.update(
        today_issue=None,
        today_issue_version=None,
        today_overlay_revision_ids=None,
        today_served_minutes=None,
    )

    receipt = enter(m, at("11:00"), stop(at("13:00"), at("16:00")))

    assert receipt["change_follow_up"] == TELL


def test_an_email_already_on_its_way_is_not_promised_the_change(morning: Morning) -> None:
    m = morning
    begin(m)
    m.regular()

    receipt = enter(m, SLOT + MINUTE, TOMORROWS_STOP)

    assert receipt["change_follow_up"] == NOBODY_WRITES


def test_a_repeated_request_says_again_what_follows(morning: Morning) -> None:
    m = morning
    begin(m)
    day_of(m, last="16:00")
    outage = {**TOMORROWS_STOP, "idempotency_key": str(uuid4())}

    first, repeated = (enter(m, at("16:00"), outage) for _ in range(2))

    assert first["change_follow_up"] == TELL_OR_FOLLOW_THE_DAY
    assert repeated == first


def test_stations_back_in_service_are_told_like_a_loss(morning: Morning) -> None:
    m = morning
    begin(m)
    m.at(SLOT - timedelta(days=2))
    loss = m.outage(
        SLOT - timedelta(days=2),
        effect="reduced_capacity",
        since=TODAY - timedelta(days=3),
    )
    day_of(m, last="16:00")
    m.at(at("16:00"))

    answer = signed_in(m.system.member).post(
        f"{plant_path(m)}outages/{loss.pk}/resolve/",
        {
            "expected_revision": loss.revision,
            "ends_at": local_day_bounds(TODAY, "Europe/Istanbul")[0].isoformat(),
        },
        content_type="application/json",
    )

    assert answer.status_code == 200, answer.content
    assert answer.json()["change_follow_up"] == TELL_OR_FOLLOW_THE_DAY


def test_a_job_that_ran_over_is_told_like_a_loss(morning: Morning) -> None:
    m = morning
    begin(m)
    job = {
        **stop(at("00:00", YESTERDAY), at("00:00")),
        "effect": "stations_out",
        "stations_out": [3, 4],
    }
    recorded = enter(m, SLOT - timedelta(days=2), job)
    day_of(m, last="16:00")
    m.at(at("16:00"))

    answer = signed_in(m.system.member).post(
        f"{plant_path(m)}outages/{recorded['id']}/still-open/",
        {"expected_revision": 1, "question": "ran_over"},
        content_type="application/json",
    )

    assert answer.status_code == 200, answer.content
    receipt = answer.json()
    assert receipt["change_follow_up"] == TELL_OR_FOLLOW_THE_DAY
    assert receipt["forecast_update"] == {
        "changed_days": 2,
        "first_date": TODAY.isoformat(),
        "last_date": TOMORROW.isoformat(),
    }


def test_the_approval_of_a_colleagues_outage_says_what_follows(morning: Morning) -> None:
    m = morning
    begin(m)
    day_of(m, last="16:00")
    m.at(at("16:00"))
    colleague = User.objects.create_user("colleague")
    Membership.objects.create(user=colleague, tenant=m.system.tenant, role=WorkspaceRole.VIEWER)
    proposed = signed_in(colleague).post(
        plant_path(m) + "change-requests/incidents/",
        {"action": "create", "idempotency_key": str(uuid4()), "values": TOMORROWS_STOP},
        content_type="application/json",
    )
    assert proposed.status_code == 201, proposed.content
    assert "change_follow_up" not in proposed.json()
    request = f"/api/tenants/{m.system.tenant.pk}/change-requests/{proposed.json()['id']}/"
    administrator = signed_in(m.system.member)

    approved = administrator.post(
        request + "approve/",
        {"review_fingerprint": administrator.get(request).json()["review_fingerprint"]},
        content_type="application/json",
    )

    assert approved.status_code == 200, approved.content
    assert approved.json()["change_follow_up"] == TELL_OR_FOLLOW_THE_DAY
