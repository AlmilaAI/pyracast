from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.operations import save_incident
from pyracast.notifications.mail import build_message
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import MORNING, TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT, attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)


def test_workbook_matches_the_published_issue_before_the_next_update_completes(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 64)
    tomorrow = issue(facts, TOMORROW, SLOT, 73, delay=timedelta(minutes=1))
    later = issue(facts, TOMORROW, SLOT + timedelta(minutes=5), 92, delay=timedelta(minutes=1))
    now = SLOT + timedelta(minutes=2)
    assert prepare_delivery(delivery, now)
    assert delivery.prepared_message is not None
    report = delivery.prepared_message["report_context"]
    sheet = attached_sheet(build_message(delivery))
    zone = ZoneInfo(system.region.timezone)
    for index, expected in enumerate((today, tomorrow)):
        target = expected.target_date
        selection = chosen_days(plant, target, target, now=now, production=lambda _: None)[target]
        assert selection.issue == expected
        assert report["days"][index].get("issue_id") == expected.pk
        assert selection.issue.payloads is not None
        normal = selection.issue.payloads["60"]
        day = datetime.combine(expected.target_date, datetime.min.time())
        starts = [i for i, cell in enumerate(sheet["A"], 1) if cell.value == day]
        summary, block = starts
        assert sheet.cell(summary, 3).value == normal["daylight"]["energy_mwh"]
        assert sheet.cell(block + 1, 1).value == expected.slot_at.astimezone(zone).replace(
            tzinfo=None
        )
        rows = normal["intervals"][9:11]
        assert [sheet.cell(block + i, 3).value for i in (3, 4)] == [r["energy_mwh"] for r in rows]
        for offset, row in enumerate(rows, 3):
            for column, key in ((1, "start"), (2, "end")):
                local = datetime.fromisoformat(row[key]).astimezone(zone).replace(tzinfo=None)
                assert sheet.cell(block + offset, column).value == local
        assert not isinstance(sheet.cell(block + 5, 2).value, datetime)

    second_slot = SLOT + timedelta(minutes=7)
    monkeypatch.setattr(timezone, "now", lambda: second_slot - timedelta(seconds=1))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="grid",
        title="New export limit",
        notes="",
        starts_at=second_slot - timedelta(minutes=1),
        ends_at=None,
        available_dc_mw=None,
        available_inverter_mw=None,
        available_export_mw=50,
    )
    second = NotificationDelivery.objects.create(
        schedule=delivery.schedule,
        region_revision=delivery.region_revision,
        scheduled_for=second_slot,
        available_at=second_slot,
        preparation_deadline=second_slot + timedelta(minutes=15),
    )
    assert prepare_delivery(second, second_slot)
    selection = chosen_days(plant, TOMORROW, TOMORROW, now=second_slot, production=lambda _: None)[
        TOMORROW
    ]
    assert selection.issue == later
    assert second.prepared_message is not None
    row = second.prepared_message["report_context"]["days"][1]
    assert row["issue_id"] == later.pk
    assert later.payloads is not None
    assert row["normal"] == later.payloads["60"]
    sheet = attached_sheet(build_message(second))
    assert sheet["C11"].value == 100
    assert sheet["D11"].value == 184
    block = max(
        index
        for index, cell in enumerate(sheet["A"], 1)
        if cell.value == datetime.combine(TOMORROW, datetime.min.time())
    )
    assert [sheet.cell(block + offset, 3).value for offset in (3, 4)] == [50, 50]
    assert [sheet.cell(block + offset, 4).value for offset in (3, 4)] == [92, 92]


@pytest.mark.parametrize("own_issue", [True, False])
def test_later_update_inside_grace_does_not_replace_the_send_slots_issue(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    own_issue: bool,
) -> None:
    system, plant, delivery, facts = method_email
    CollectionJob.objects.create(
        binding=system.binding,
        scheduled_for=SLOT,
        available_at=SLOT,
        target_date=TOMORROW,
        status="succeeded",
    )
    from pyracast.method_forecasts.models import MethodSlotJob

    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=MORNING,
        available_at=MORNING,
        status="succeeded" if own_issue else "failed",
    )
    slot = SLOT if own_issue else SLOT - timedelta(hours=1)
    preferred = issue(
        facts,
        TOMORROW,
        slot,
        60,
        delay=timedelta(minutes=1),
        reference=MORNING if own_issue else slot,
    )
    newer = issue(facts, TOMORROW, SLOT + timedelta(minutes=5), 90, delay=timedelta(minutes=1))
    now = SLOT + timedelta(minutes=7)
    selection = chosen_days(plant, TOMORROW, TOMORROW, now=now, production=lambda _: None)[TOMORROW]
    assert selection.issue == newer
    assert prepare_delivery(delivery, now)
    assert delivery.prepared_message is not None
    row = delivery.prepared_message["report_context"]["days"][1]
    assert row.get("issue_id") == preferred.pk
    assert delivery.forecast_kind == ("current" if own_issue else "saved_complete")
    message = build_message(delivery)
    note = "Newer forecast data was not available."
    assert (note in message.body) is not own_issue
    assert f"{'10:00' if own_issue else '09:00'} (UTC+3)" in message.body
    sheet = attached_sheet(message)
    assert sheet["C11"].value == 120
    assert (note in [cell.value for cell in sheet["A"]]) is not own_issue
