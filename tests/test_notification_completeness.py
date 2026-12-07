from datetime import timedelta

import pytest

from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import prepare_delivery
from pyracast.notifications.scheduler import enqueue_due
from tests.support.invariants import stored_again
from tests.support.method_email import TOMORROW, enroll_reminder, issue
from tests.support.notifications import SLOT, configured

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("complete", [True, False])
def test_delivery_completeness_matches_the_electrical_total(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    if not complete:
        assert selected.payloads is not None
        selected.payloads["60"]["daylight"].update(energy_mwh=None, coverage_fraction=0.5)
        stored_again(selected)
    delivery = NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])

    assert prepare_delivery(delivery, SLOT)

    assert delivery.prepared_message is not None
    assert delivery.method_issue_id == selected.pk
    assert delivery.forecast_complete is complete
    normal = delivery.prepared_message["report_context"]["days"][1]["normal"]
    assert normal["daylight"]["energy_mwh"] == (100 if complete else None)


def test_unavailable_delivery_has_no_complete_total() -> None:
    configured()
    delivery = NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])
    assert prepare_delivery(delivery, SLOT)
    assert delivery.prepared_message is not None
    assert delivery.forecast_complete is False
