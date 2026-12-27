from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from pyracast.hosted_weather.models import HostedRun
from pyracast.metering.collection_models import MeterCollection, MeterIncident, MeterPeriod
from pyracast.metering.models import EpiasCollectionJob
from pyracast.metering.status import unread_market_days
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.platform_admin.first_page import overview_context
from pyracast.regions.models import Region
from tests.support.api import verified_admin
from tests.support.customer_ranks import mail_to
from tests.support.delivery_health import answering_broker, dispatched
from tests.support.domain import NOW
from tests.support.metering_settlement import link_settlement
from tests.support.method_issues import capacity_of
from tests.support.mixed_plants import meter_answer_changed
from tests.support.plant_operations import make_plant
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)

# 09:00 in Istanbul on the day of NOW.
SLOT = datetime(2026, 11, 9, 6, tzinfo=UTC)


def first_page() -> str:
    client, _ = verified_admin()
    return client.get(reverse("admin:index")).content.decode()


def section(page: str, heading: str) -> str:
    return page.split(f'id="{heading}"', 1)[1].split("</section>", 1)[0]


def test_the_first_page_says_whether_todays_customer_email_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _system, plant = make_plant(monkeypatch)
    mail_to(plant, effective_from=NOW - timedelta(days=30))
    Region.objects.filter(pk=plant.region_id).update(approved_at=NOW - timedelta(days=30))

    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=1))
    before = overview_context()["mail"]
    assert (before.due_at, before.missing) == (SLOT, ())

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    late = section(first_page(), "mail-title")
    assert "Not sent" in late
    assert "Did not get today's email: 1 of 1." in late
    assert "on purpose" not in late
    assert f">{plant.name}</a> · Late" in late

    plant.region.refresh_from_db()
    NotificationDelivery.objects.create(
        schedule=ReminderSchedule.objects.get(),
        scheduled_for=SLOT,
        available_at=SLOT,
        preparation_deadline=SLOT,
        region_revision=plant.region.revision,
        status="sent",
        sent_at=SLOT,
        transmit_started_at=SLOT,
        prepared_at=SLOT,
        forecast_kind="current",
        forecast_complete=True,
        prepared_message={"format": "plain"},
        language="tr",
    )
    sent = section(first_page(), "mail-title")
    assert "Sent to 1 plant at 09:00." in sent
    assert plant.name not in sent

    # A second row of the day does not undo the email that left.
    again = NotificationDelivery.objects.get()
    again.pk, again.scheduled_for, again.status = None, SLOT + timedelta(hours=1), "failed"
    again.sent_at, again.message_token = None, uuid4()
    again.save(force_insert=True)
    assert overview_context()["mail"].missing == ()
    NotificationDelivery.objects.filter(pk=again.pk).delete()

    delivery = NotificationDelivery.objects.all()
    delivery.update(forecast_complete=False)
    assert "Sent with part of the forecast missing:" in section(first_page(), "mail-title")
    delivery.update(forecast_complete=True, forecast_kind="unavailable")
    assert "Sent without a forecast:" in section(first_page(), "mail-title")

    unsent = {"sent_at": None, "forecast_kind": "", "forecast_complete": None, "prepared_at": None}
    # An email left unsent on purpose is not one that failed to leave.
    for reason, why in (
        ("no_recipients", "The recipient list is empty."),
        ("recipient_limit_exceeded", "The recipient list is over the limit."),
        ("provisional_forecast", "The first forecast is not settled yet."),
        ("restored", "It may have left before the database was restored."),
    ):
        delivery.update(status="skipped", last_error=reason, **unsent)
        assert (overview_context()["mail"].planned, overview_context()["mail"].missing) == (0, ())
        held = section(first_page(), "mail-title")
        assert "Gets none today on purpose:" in held
        assert f">{plant.name}</a> · {why}" in held
        assert "No customer email is due today." not in held
    delivery.update(status="skipped", last_error="missed_schedule")
    assert [link.note for link in overview_context()["mail"].missing] == ["Skipped"]
    delivery.update(last_error="")
    delivery.update(status="failed", **unsent)
    assert [link.note for link in overview_context()["mail"].missing] == ["Not sent"]
    delivery.update(status="pending", scheduled_for=NOW)
    assert (overview_context()["mail"].due_at, overview_context()["mail"].missing) == (NOW, ())


def loaded_runs(latitude: Decimal, longitude: Decimal, count: int) -> None:
    base = datetime(2026, 10, 1, tzinfo=UTC)
    HostedRun.objects.bulk_create(
        HostedRun(
            model="icon_global",
            kind="single_run",
            run_time=base - timedelta(hours=6 * number),
            first_hour=base - timedelta(hours=6 * number),
            hour_count=72,
            latitude=latitude,
            longitude=longitude,
            mode="paid",
            cell_latitude=36,
            cell_longitude=29,
            elevation_m=1,
            ghi=[0] * 72,
            dni=[0] * 72,
            dhi=[0] * 72,
            temperature_2m=[0] * 72,
            wind_speed_10m=[0] * 72,
            request={},
            fetched_at=NOW - timedelta(minutes=10 * number),
            sha256=f"{number:064x}",
        )
        for number in range(count)
    )


def history(plant: Plant, days: int = 365) -> PlantMethodFacts:
    return PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=750,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=NOW.date() - timedelta(days=days),
        recorded_at=NOW,
        actor=User.objects.earliest("pk"),
        reason="test",
    )


def calculated_days(facts: PlantMethodFacts, *, finished: int, left: int) -> None:
    plant = facts.plant
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        origin="automatic",
        first_day=NOW.date() - timedelta(days=finished + left),
        last_day=NOW.date() - timedelta(days=1),
        created_at=NOW,
        times=["08:40"],
    )
    RetrospectiveUnit.objects.bulk_create(
        RetrospectiveUnit(
            request=request,
            target_date=(day := NOW.date() - timedelta(days=1 + number)),
            slot_at=datetime(day.year, day.month, day.day, 5, 40, tzinfo=UTC) - timedelta(days=1),
            available_at=NOW,
            status="done" if number < finished else "pending",
            outcome="computed" if number < finished else "",
            finished_at=NOW - timedelta(minutes=10 * number) if number < finished else None,
        )
        for number in range(finished + left)
    )


def test_past_days_being_loaded_end_by_themselves_and_are_dated_by_their_pace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch, mounting_type="tracking")
    answering_broker(monkeypatch)
    dispatched()
    feed = weather_feed(plant, entry_remaining_items=200, opened_at=NOW - timedelta(hours=1))
    facts = history(plant)
    Region.objects.filter(pk=system.region.pk).update(approved_at=NOW - timedelta(days=2))

    young = first_page()
    ends = section(young, "endings-title")
    assert "The past days of 1 plant are still being calculated." in ends
    assert "The day is not known yet." in ends
    # A first forecast does not wait for all past days, so a missing one is still named, but only
    # once the plant has had a morning round.
    assert "Plants not forecast yet" in young
    Region.objects.filter(pk=system.region.pk).update(approved_at=NOW)
    assert "Plants not forecast yet" not in first_page()

    type(feed).objects.filter(pk=feed.pk).update(opened_at=NOW - timedelta(hours=10))
    loaded_runs(feed.latitude, feed.longitude, 60)
    # The weather has a pace, the calculation after it has none yet.
    assert "The day is not known yet." in section(first_page(), "endings-title")
    calculated_days(facts, finished=60, left=0)
    # 60 runs in ten hours: 200 more take 33 hours. The 219 past days come after them: 36 hours.
    assert "About 12 November, Thursday." in section(first_page(), "endings-title")

    # What the month's requests cannot hold has no day.
    type(feed).objects.filter(pk=feed.pk).update(entry_remaining_items=10_000_000)
    ends = section(first_page(), "endings-title")
    assert "request limit is too low" in ends
    assert "About " not in ends
    assert "The day is not known yet." not in ends
    assert "Nothing to do." not in ends

    # A point whose work is not counted yet promises nothing.
    type(feed).objects.filter(pk=feed.pk).update(entry_remaining_items=None)
    assert "The day is not known yet." in section(first_page(), "endings-title")

    Region.objects.filter(pk=system.region.pk).update(latitude=10)
    assert 'id="endings-title"' not in first_page()


def test_past_days_are_counted_until_the_last_is_calculated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = link_settlement(monkeypatch)
    facts = history(linked.plant)
    Region.objects.filter(pk=linked.plant.region_id).update(approved_at=NOW)
    jobs = EpiasCollectionJob.objects.filter(connection=linked)
    jobs.update(background=True, status="pending", created_at=NOW - timedelta(hours=14))
    first = jobs.order_by("pk").first()
    assert first is not None
    words = "The past days of 1 plant are still being calculated."

    unknown = section(first_page(), "endings-title")
    assert words in unknown
    assert "The day is not known yet." in unknown

    # Production has a pace, the calculation has none yet.
    jobs.filter(pk=first.pk).update(status="succeeded", attempt_ended_at=NOW - timedelta(hours=1))
    assert "The day is not known yet." in section(first_page(), "endings-title")

    # A code EPİAŞ no longer lists is a step of ours, not something that ends by itself.
    feeds = MeterCollection.objects.all()
    feeds.update(status="blocked_directory", block_reason="directory_omitted")
    assert words not in first_page()
    feeds.update(status="active", block_reason="")

    # A figure EPİAŞ has not published yet is not work of ours: only the calculation is left.
    jobs.exclude(pk=first.pk).update(status="awaiting_publication", last_error="unpublished_data")
    assert words not in first_page()
    calculated_days(facts, finished=60, left=200)
    assert words in section(first_page(), "endings-title")
    # 60 days in the last ten hours: 200 more take past the next day in Istanbul.
    assert "About 11 November, Wednesday." in section(first_page(), "endings-title")

    RetrospectiveUnit.objects.update(status="done", outcome="computed", finished_at=NOW)
    assert 'id="endings-title"' not in first_page()


def test_real_time_days_of_a_settled_month_are_not_waited_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = link_settlement(monkeypatch)
    history(linked.plant)
    Region.objects.filter(pk=linked.plant.region_id).update(approved_at=NOW)
    months = MeterPeriod.objects.filter(collection__source_kind="settlement_injection")
    months.update(coverage_state="complete")
    settled = months.latest("period_end").period_end
    EpiasCollectionJob.objects.filter(connection=linked).update(
        background=True, status="succeeded", created_at=NOW - timedelta(hours=14)
    )
    EpiasCollectionJob.objects.filter(
        connection=linked, source_kind="realtime_generation", target_date__lte=settled
    ).update(status="pending")
    words = "The past days of 1 plant are still being calculated."

    assert words not in first_page()
    months.filter(period_end=settled).update(coverage_state="withdrawn")
    assert words in section(first_page(), "endings-title")


def test_a_plant_without_past_days_is_not_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    linked = link_settlement(monkeypatch)
    history(linked.plant, days=30)
    Region.objects.filter(pk=linked.plant.region_id).update(approved_at=NOW)
    EpiasCollectionJob.objects.filter(connection=linked).update(
        background=True, status="pending", created_at=NOW - timedelta(hours=14)
    )

    assert 'id="endings-title"' not in first_page()


def test_a_refused_epias_answer_is_one_named_row_and_the_plant_page_shows_the_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    answering_broker(monkeypatch)
    dispatched()
    meter_answer_changed(system, plant, monkeypatch)
    feed = MeterCollection.objects.get(
        source_kind="realtime_generation", metersubscription__plant=plant
    )
    period = MeterPeriod.objects.filter(collection=feed).earliest("period_start")
    MeterIncident.objects.filter(collection=feed).update(period=period)

    problems = section(first_page(), "health-title")

    assert problems.count("<strong>EPİAŞ data could not be read</strong>") == 1
    assert f">{plant.name}</a>" in problems
    days = unread_market_days(plant.pk)
    assert days == [(period.period_start, period.period_end)]
    client, _ = verified_admin()
    shown = client.get(reverse("admin:workspace_plant", args=(system.region.pk,)))
    assert "so these days are missing" in shown.content.decode()
    market = client.get(reverse("admin:workspace_market_collection")).content.decode()
    assert plant.name in market


def test_the_first_page_asks_for_an_offer_only_while_none_is_on_its_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    mail_to(plant, effective_from=NOW - timedelta(days=30))
    url = reverse("admin:workspace_plant_last_mail", args=(system.region.pk,))

    assert url in section(first_page(), "waiting-title")

    plant.lastmailday_set.create(day=date(2026, 12, 1), trial=True, set_by=system.admin, set_at=NOW)
    assert url not in section(first_page(), "waiting-title")


@pytest.mark.parametrize(("plants", "shown", "folded"), [(5, 5, 0), (7, 5, 2)])
def test_a_long_waiting_list_folds_after_five_rows(plants: int, shown: int, folded: int) -> None:
    rows = [
        {"name": f"Plant {index}", "review_url": "/x", "plant_name": f"Plant {index}"}
        for index in range(plants)
    ]

    html = render_to_string(
        "admin/workspace/folded_rows.html",
        {"rows": rows, "row": "admin/workspace/overview_ended_file.html"},
    )

    above, _, below = html.partition("<details")
    assert above.count("row-title") == shown
    assert below.count("row-title") == folded
    assert (f"and {folded} more plants" in below) == bool(folded)


@pytest.mark.parametrize(("total", "open_names", "folded"), [(3, 3, 0), (5, 3, 2)])
def test_a_long_list_of_names_folds_after_three(total: int, open_names: int, folded: int) -> None:
    plants = [{"url": f"/p/{n}/", "name": f"Plant {n}"} for n in range(total)]
    html = render_to_string("admin/workspace/folded_names.html", {"plants": plants})
    shown, _, rest = html.partition("<details")
    assert shown.count("<li>") == open_names
    assert rest.count("<li>") == folded


def test_other_workspaces_with_the_code_fold_after_three() -> None:
    others = [
        {"plant_url": f"/p/{n}/", "workspace": f"Firm {n}", "status_label": "Approved"}
        for n in range(5)
    ]
    html = render_to_string(
        "admin/regions/region/other_workspaces.html", {"other_code_workspaces": others}
    )
    shown, _, rest = html.partition("<details")
    assert shown.count('<a href="/p/') == 3
    assert rest.count('<a href="/p/') == 2
    assert "and 2 more" in rest
