from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.core.mail import EmailMessage

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE
from pyracast.incidents.operations import save_incident
from pyracast.mail.errors import DeliveryUncertainError
from pyracast.metering.models import OfficialScheduleBasis, OfficialScheduleHour
from pyracast.method_forecasts.part_out import WHOLE_PLANT, DayWithoutLosses
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import PlantConfiguration
from pyracast.shared_correction.part_out import WholeHour, WholePlantDay
from tests.support.filed_plans import HOUR, filed_url, record_for, signed_in
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT
from tests.support.official_schedule import automatic_mapping, record_basis, stored_snapshot
from tests.support.updated_forecast_mail import (
    CHANGE,
    DUE,
    MINUTE,
    SECOND,
    Morning,
    lowered_version,
    mail_plant,
    on_record_days,
)
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

READY = SLOT - 8 * MINUTE
CLOSE = SLOT + 6 * HOUR + 30 * MINUTE
MIDNIGHT = datetime.combine(TOMORROW, time.min, TIMEZONE)


def page(site: Morning, at: datetime, minutes: int = 60, *, day: date = TOMORROW) -> dict[str, Any]:
    site.at(at)
    path = filed_url(site.facts.plant).replace("filed-plan/", "forecast/")
    client = signed_in(site.system.member)
    response = client.get(path, {"date": day.isoformat(), "resolution_minutes": str(minutes)})
    assert response.status_code == 200, response.content
    return cast(dict[str, Any], response.json())


def reference(
    site: Morning, at: datetime, kind: str, stamp: datetime, minutes: int = 60
) -> dict[int, float | None]:
    data = page(site, at, minutes)
    ref = data["reference"]
    assert ref["kind"] == kind
    assert datetime.fromisoformat(ref["at"]) == stamp
    return {
        datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour: row["energy_mwh"]
        for row in ref["hours"]
    }


def test_morning_and_offsetting_changes_in_quarters(morning: Morning) -> None:
    morning.publish(READY, hours=(4, 5), quarters=True)
    morning.publish(CHANGE, hours=(5, 4), quarters=True)
    hours = reference(morning, CHANGE, "morning", READY, 15)
    data = page(morning, CHANGE, 15)
    assert [row["delta_mwh"] for row in data["reference"]["hours"] if row["delta_mwh"]] == [1, -1]
    rows = data["result"]["intervals"]
    assert len(rows) == 96
    assert (hours[9], hours[10]) == (4, 5)
    assert [sum(row["energy_mwh"] for row in rows[4 * h : 4 * h + 4]) for h in (9, 10)] == [5, 4]


@pytest.mark.parametrize("hour", [12, 14])
def test_sent_version_then_confirmation_at_close_and_retraction(
    morning: Morning, hour: int
) -> None:
    morning.configure(SLOT - HOUR, send_time=time(hour))
    issue = morning.publish(READY)
    version = lowered_version(issue, CHANGE)
    sent = SLOT + (hour - 9) * HOUR
    delivery = morning.sent(sent)
    assert delivery.method_issue_version_id == version.pk
    lowered_version(issue, sent + MINUTE, 2)
    morning.at(CLOSE - MINUTE)
    plant = morning.facts.plant
    actor = morning.system.member
    record_for(plant, actor, day=TOMORROW)
    assert reference(morning, CLOSE - SECOND, "sent", sent)[9] == 45
    assert reference(morning, CLOSE, "confirmed", CLOSE - MINUTE)[9] == 1
    response = signed_in(actor).post(
        filed_url(plant) + "retract/",
        {"target_date": TOMORROW.isoformat(), "expected_revision": 1},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert reference(morning, CLOSE + SECOND, "sent", sent)[9] == 45


def test_uncertain_update_never_replaces_a_sent_forecast(morning: Morning) -> None:
    def lose_confirmation(message: EmailMessage) -> None:
        raise DeliveryUncertainError

    update = morning.change()
    with replying(lose_confirmation):
        assert not process_notification(update.pk, DUE)
    update.refresh_from_db()
    assert update.status == "uncertain"
    assert reference(morning, DUE, "sent", SLOT)[9] == 50


def test_sent_stop_is_not_replaced_by_its_cancellation(morning: Morning) -> None:
    morning.publish(READY)
    stop = morning.outage(SLOT - MINUTE, since=MIDNIGHT + 9 * HOUR, until=MIDNIGHT + 10 * HOUR)
    sent = morning.sent()
    assert sent.tomorrow_overlay_revision_ids
    morning.cancel(stop, CHANGE)
    hours = reference(morning, CHANGE, "sent", SLOT)
    assert (hours[9], hours[10]) == (0, 50)
    assert page(morning, CHANGE)["result"]["intervals"][9]["energy_mwh"] == 50


@pytest.mark.parametrize("now", [SLOT, CLOSE - HOUR])
def test_filing_deadlines_do_not_wait_for_the_forecast(morning: Morning, now: datetime) -> None:
    data = page(morning, now)
    assert data["result"] is None
    assert data["reference"] is None
    gates = data["plan_deadlines"]
    assert gates is not None
    assert datetime.fromisoformat(gates["sale"]) == SLOT + 3 * HOUR + 30 * MINUTE
    assert datetime.fromisoformat(gates["plan"]) == CLOSE


def test_non_filing_plant_and_provisional(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = mail_plant(monkeypatch, small=True, label="small")
    assert page(small, READY)["plan_deadlines"] is None
    small.publish(READY, power=0.04)
    assert page(small, CLOSE)["plan_deadlines"] is None
    assert reference(small, CLOSE, "morning", READY)[9] == 0.04
    on_record_days(morning.publish(READY), 2)
    assert page(morning, CLOSE)["reference"] is None


def test_official_arrival_and_confirmation_priority(morning: Morning) -> None:
    morning.publish(READY)
    morning.sent()
    at = MIDNIGHT + 5 * MINUTE
    assert reference(morning, MIDNIGHT, "sent", SLOT)[9] == 50
    morning.at(at)
    plant = morning.facts.plant
    mapping = automatic_mapping(morning.system, plant, TOMORROW, at)
    config = plant.current_configuration
    assert config
    record_basis(
        OfficialScheduleBasis.objects.create(
            mapping=mapping,
            starts_on=TOMORROW,
            confirmed_by=morning.system.admin,
            measurement_basis=config.measurement_basis,
            confirmed_at=at,
        )
    )
    snapshot = stored_snapshot(mapping, TOMORROW, at)
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot, interval_start=MIDNIGHT + i * HOUR, planned_mwh=Decimal(7)
        )
        for i in range(24)
    )
    assert reference(morning, at + SECOND, "published", at)[9] == 7
    record_for(plant, morning.system.member, day=TOMORROW)
    assert reference(morning, at + MINUTE, "confirmed", at + SECOND)[9] == 1


def test_successful_update_supersedes_the_regular_mail(morning: Morning) -> None:
    update = morning.change()
    morning.at(DUE)
    assert process_notification(update.pk, DUE)
    assert reference(morning, DUE + SECOND, "sent", DUE)[9] == 45


def test_first_morning_catch_up_is_the_reference_for_an_intraday_issue(morning: Morning) -> None:
    day = date(2027, 1, 6)
    check = datetime(2027, 1, 5, 9, 25, tzinfo=TIMEZONE)
    ready = check + MINUTE
    issue(morning.facts, day, check, 40, delay=MINUTE, reference=check.replace(hour=8, minute=40))
    later = check.replace(hour=10, minute=20)
    issue(morning.facts, day, later, 45)

    data = page(morning, later, day=day)
    ref = data["reference"]
    assert ref is not None
    assert ref["kind"] == "morning"
    assert datetime.fromisoformat(ref["at"]) == ready
    assert [
        (
            datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour,
            row["energy_mwh"],
            row["delta_mwh"],
        )
        for row in ref["hours"]
        if row["delta_mwh"]
    ] == [(9, 40, 5), (10, 40, 5)]


def test_intraday_issue_alone_is_not_a_morning_reference(morning: Morning) -> None:
    day = date(2027, 1, 6)
    later = datetime(2027, 1, 5, 10, 20, tzinfo=TIMEZONE)
    issue(morning.facts, day, later, 45)
    data = page(morning, later, day=day)
    assert data["result"]["intervals"][9]["energy_mwh"] == 45
    assert data["reference"] is None


def test_first_catch_up_keeps_its_own_outages_and_values(morning: Morning) -> None:
    ready = SLOT + 26 * MINUTE
    stop = morning.outage(ready - MINUTE, since=MIDNIGHT + 9 * HOUR, until=MIDNIGHT + 10 * HOUR)
    row = morning.publish(ready, power=40)
    morning.cancel(stop, ready + MINUTE)
    lowered_version(row, ready + 2 * MINUTE)
    morning.publish(ready + 30 * MINUTE, power=45)
    hours = reference(morning, CHANGE, "morning", ready)
    assert (hours[9], hours[10]) == (0, 40)


def test_partial_morning_does_not_borrow_the_current_hour(morning: Morning) -> None:
    morning.publish(READY, partial=True)
    morning.publish(CHANGE)
    hours = reference(morning, CHANGE, "morning", READY)
    assert hours[9] == 50
    assert hours[10] is None


@pytest.mark.parametrize(("effect", "expected"), [("reduced_capacity", 30), ("grid_limit", 20)])
def test_sent_partial_loss_survives_its_cancellation(
    morning: Morning, effect: str, expected: int
) -> None:
    hours = tuple(
        WholeHour(50.0, (50.0,)) if i in (9, 10) else WholeHour(0.0, ()) for i in range(24)
    )
    whole = DayWithoutLosses(WholePlantDay(100.0, hours), (), 850.0)
    issue(morning.facts, TOMORROW, READY, 50, stages={WHOLE_PLANT: whole.as_dict()})
    morning.at(SLOT - MINUTE)
    loss = save_incident(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.facts.plant_id,
        kind="grid",
        title="Limit",
        notes="",
        effect=effect,
        starts_at=MIDNIGHT + 9 * HOUR,
        ends_at=MIDNIGHT + 10 * HOUR,
        stations_out=[],
        available_dc_mw=60 if effect == "reduced_capacity" else None,
        grid_limit_mw=20 if effect == "grid_limit" else None,
    )
    sent = morning.regular()
    at = sent.preparation_deadline
    morning.at(at)
    assert process_notification(sent.pk, at)
    sent.refresh_from_db()
    assert sent.tomorrow_overlay_revision_ids == []
    assert sent.prepared_message
    report = sent.prepared_message["report_context"]["days"][1]
    assert report["normal"]["intervals"][9]["energy_mwh"] == expected
    morning.cancel(loss, CHANGE)
    assert page(morning, CHANGE)["result"]["intervals"][9]["energy_mwh"] == 50
    assert reference(morning, CHANGE, "sent", at)[9] == expected


def test_today_uses_its_own_column_in_the_sent_report(morning: Morning) -> None:
    today = issue(morning.facts, TODAY, SLOT - 24 * HOUR, 40)
    morning.publish(READY, power=50)
    sent = morning.sent()
    assert sent.today_issue_id == today.pk
    ref = page(morning, SLOT + MINUTE, day=TODAY)["reference"]
    assert ref["kind"] == "sent"
    assert [hour["energy_mwh"] for hour in ref["hours"] if hour["energy_mwh"]] == [40, 40]


def test_morning_keeps_the_version_ready_at_the_cutoff(morning: Morning) -> None:
    row = morning.publish(READY)
    lowered_version(row, SLOT)
    lowered_version(row, CHANGE, 2)
    assert reference(morning, CHANGE, "morning", SLOT)[9] == 45
    assert page(morning, CHANGE)["result"]["intervals"][9]["energy_mwh"] == 40.5


@pytest.mark.parametrize(("recorded", "expected"), [(READY - MINUTE, 0), (SLOT - MINUTE, 50)])
def test_morning_uses_only_stops_known_at_the_displayed_time(
    morning: Morning, recorded: datetime, expected: int
) -> None:
    morning.publish(READY)
    stop = morning.outage(recorded, since=MIDNIGHT + 9 * HOUR, until=MIDNIGHT + 10 * HOUR)
    morning.cancel(stop, CHANGE)
    assert reference(morning, CHANGE, "morning", READY)[9] == expected
    assert page(morning, CHANGE)["result"]["intervals"][9]["energy_mwh"] == 50


def test_provisional_morning_cannot_stand_for_a_settled_forecast(morning: Morning) -> None:
    on_record_days(morning.publish(READY), 2)
    morning.publish(CHANGE)
    data = page(morning, CHANGE)
    assert data["provisional_record_days"] is None
    assert data["reference"] is None


@pytest.mark.parametrize("damage", ["wrong_version", "missing_figure"])
def test_unusable_sent_report_leaves_the_live_forecast_intact(
    morning: Morning, damage: str
) -> None:
    morning.publish(READY)
    sent = morning.sent()
    assert sent.prepared_message
    report = sent.prepared_message["report_context"]["days"][1]
    if damage == "wrong_version":
        report["version_id"] = -1
    else:
        del report["normal"]
    NotificationDelivery.objects.filter(pk=sent.pk).update(prepared_message=sent.prepared_message)
    data = page(morning, CHANGE)
    assert data["result"]["intervals"][9]["energy_mwh"] == 50
    assert reference(morning, CHANGE, "morning", READY)[9] == 50


def publish_with_gap(site: Morning, at: datetime, hour: int) -> None:
    row = site.publish(at)
    assert row.payloads
    payload = row.payloads["60"]
    payload["intervals"][hour].update(energy_mwh=None, mean_power_mw=None, complete=False)
    payload["daylight"].update(energy_mwh=None, coverage_fraction=0.5, complete=False)
    payload.update(energy_mwh=None, complete=False)
    stored_again(row)


@pytest.mark.parametrize("hour", [9, 10])
@pytest.mark.parametrize("minutes", [15, 60])
def test_shared_daylight_gap_stays_in_the_comparison(
    morning: Morning, hour: int, minutes: int
) -> None:
    morning.outage(
        READY - MINUTE,
        since=MIDNIGHT + hour * HOUR,
        until=MIDNIGHT + (hour + 1) * HOUR,
        effect="reduced_capacity",
    )
    morning.publish(READY)
    morning.publish(CHANGE, quarters=minutes == 15)
    data = page(morning, CHANGE, minutes)
    steps = 60 // minutes
    intervals = data["result"]["intervals"][hour * steps : (hour + 1) * steps]
    assert [item["energy_mwh"] for item in intervals] == [None] * steps
    rows = {
        datetime.fromisoformat(item["start"]).astimezone(TIMEZONE).hour: item
        for item in data["reference"]["hours"]
    }
    assert rows[hour]["energy_mwh"] is None
    assert rows[hour]["delta_mwh"] is None
    other_hour = 10 if hour == 9 else 9
    assert rows[other_hour]["delta_mwh"] == 0


def test_disjoint_sent_hours_fall_back_to_the_whole_morning(morning: Morning) -> None:
    morning.configure(SLOT - HOUR, send_time=time(12))
    morning.publish(READY, power=40)
    publish_with_gap(morning, CHANGE, 10)
    sent = morning.sent(SLOT + 3 * HOUR)
    assert sent.prepared_message
    sent_rows = sent.prepared_message["report_context"]["days"][1]["normal"]["intervals"]
    assert [item["energy_mwh"] for item in sent_rows[9:11]] == [50, None]
    at = SLOT + 4 * HOUR
    publish_with_gap(morning, at, 9)
    hours = reference(morning, at, "morning", READY)
    assert (hours[9], hours[10]) == (40, 40)


def test_rejected_update_falls_back_to_the_previous_sent_report(morning: Morning) -> None:
    update = morning.change()
    morning.at(DUE)
    assert process_notification(update.pk, DUE)
    update.refresh_from_db()
    assert update.prepared_message
    del update.prepared_message["report_context"]["days"][1]["normal"]
    NotificationDelivery.objects.filter(pk=update.pk).update(
        prepared_message=update.prepared_message
    )
    assert reference(morning, DUE + SECOND, "sent", SLOT)[9] == 50


def test_only_matching_night_zeros_do_not_make_a_reference(morning: Morning) -> None:
    publish_with_gap(morning, READY, 10)
    publish_with_gap(morning, CHANGE, 9)
    assert page(morning, CHANGE)["reference"] is None


def test_damaged_morning_does_not_hide_the_current_forecast(morning: Morning) -> None:
    early = morning.publish(READY)
    assert early.steps
    early.steps[0]["power_mw"] = None
    stored_again(early)
    morning.publish(CHANGE, power=45)
    data = page(morning, CHANGE)
    assert data["result"]["intervals"][9]["energy_mwh"] == 45
    assert data["reference"] is None


@pytest.mark.parametrize("zone", ["Asia/Kolkata", "Asia/Kathmandu"])
def test_quarters_and_hours_compare_the_same_local_hours(morning: Morning, zone: str) -> None:
    region = morning.system.region
    region.timezone = zone
    region.save(update_fields=("timezone",))
    PlantConfiguration.objects.filter(plant=morning.facts.plant).update(timezone=zone)
    morning.publish(READY, hours=(4, 5), quarters=True)
    morning.publish(CHANGE, hours=(5, 7), quarters=True)

    hourly, quarters = (page(morning, CHANGE, minutes) for minutes in (60, 15))
    assert quarters["result"]["resolution_minutes"] == 15
    assert hourly["reference"]["kind"] == "morning"
    changed = [
        (datetime.fromisoformat(row["start"]).astimezone(ZoneInfo(zone)).time(), row["delta_mwh"])
        for row in hourly["reference"]["hours"]
        if row["delta_mwh"]
    ]
    assert changed == [(time(9), 1), (time(10), 2)]
    assert quarters["reference"] == hourly["reference"]


def test_hand_check_example_delay_fallback_correction_and_unchanged_outputs(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.db import transaction

    from pyracast.plants.filed_plan import publish_filed_plan_availability
    from tests.support.filed_plans import declaration

    plant = morning.facts.plant
    actor = morning.system.member
    client = signed_in(actor)
    path = filed_url(plant)

    morning.publish(READY, power=27.8746)
    delivery = morning.sent()
    before_mail_payload = delivery.prepared_message
    before_forecast = page(morning, CLOSE)
    before_intervals = before_forecast["result"]["intervals"]

    # Published first KGÜP arrives at 00:05 with 28.000 MWh at 09:00.
    at = MIDNIGHT + 5 * MINUTE
    morning.at(at)
    mapping = automatic_mapping(morning.system, plant, TOMORROW, at)
    config = plant.current_configuration
    assert config
    record_basis(
        OfficialScheduleBasis.objects.create(
            mapping=mapping,
            starts_on=TOMORROW,
            confirmed_by=morning.system.admin,
            measurement_basis=config.measurement_basis,
            confirmed_at=at,
        )
    )
    snapshot = stored_snapshot(mapping, TOMORROW, at)
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot,
            interval_start=MIDNIGHT + i * HOUR,
            planned_mwh=Decimal("28.000") if i == 9 else Decimal("0.000"),
        )
        for i in range(24)
    )
    assert reference(morning, at + SECOND, "published", at)[9] == 28.0

    perf_path = path.replace("filed-plan/", "performance/")
    perf_params = {"start_date": TOMORROW.isoformat(), "end_date": TOMORROW.isoformat()}
    day_after = MIDNIGHT + 25 * HOUR
    morning.at(day_after)
    before_perf = client.get(perf_path, perf_params)
    assert before_perf.status_code == 200, before_perf.content
    before_scores = before_perf.json()

    # Publication delay: confirmation saved without on_commit publication falls back to published.
    body = declaration("0", day=TOMORROW, revision=0)
    body["hours"][9]["energy_mwh"] = "28.000"
    with monkeypatch.context() as delayed:
        delayed.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
        morning.at(at + 2 * SECOND)
        res = client.post(path, body, content_type="application/json")
        assert res.status_code == 200, res.content
    assert reference(morning, at + 3 * SECOND, "published", at)[9] == 28.0

    # Once published, confirmation wins: 27.8746 displays 27.875 vs 28.000 -> delta -0.125 MWh.
    assert publish_filed_plan_availability(plant.pk, clock=lambda: at + 4 * SECOND) == 1
    confirmed_page = page(morning, at + 5 * SECOND)
    assert confirmed_page["reference"]["kind"] == "confirmed"
    h9 = next(
        row
        for row in confirmed_page["reference"]["hours"]
        if datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour == 9
    )
    assert h9["energy_mwh"] == 28.0
    assert round(Decimal("27.8746"), 3) - Decimal("28.000") == Decimal("-0.125")
    assert h9["delta_mwh"] == pytest.approx(-0.1254, abs=1e-6)

    # Correction to 27.800 (revision 2) takes precedence over revision 1 and published -> +0.075.
    corrected_body = declaration("0", day=TOMORROW, revision=1)
    corrected_body["hours"][9]["energy_mwh"] = "27.800"
    morning.at(at + 6 * SECOND)
    res2 = client.post(path, corrected_body, content_type="application/json")
    assert res2.status_code == 200, res2.content
    assert res2.json()["revision"] == 2

    corrected_page = page(morning, at + 7 * SECOND)
    assert corrected_page["reference"]["kind"] == "confirmed"
    h9_after = next(
        row
        for row in corrected_page["reference"]["hours"]
        if datetime.fromisoformat(row["start"]).astimezone(TIMEZONE).hour == 9
    )
    assert h9_after["energy_mwh"] == 27.8
    assert round(Decimal("27.8746"), 3) - Decimal("27.800") == Decimal("0.075")
    assert h9_after["delta_mwh"] == pytest.approx(0.0746, abs=1e-6)

    # Forecast values, official comparison scores and daily mail stay unchanged.
    assert corrected_page["result"]["intervals"] == before_intervals
    morning.at(day_after)
    after_perf = client.get(perf_path, perf_params)
    assert after_perf.status_code == 200, after_perf.content
    assert after_perf.json() == before_scores
    delivery.refresh_from_db()
    assert delivery.prepared_message == before_mail_payload
