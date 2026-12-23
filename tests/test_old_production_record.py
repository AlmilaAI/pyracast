from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import finish_incident
from pyracast.irradiance import local_day_bounds
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import issue_basis
from pyracast.method_forecasts.production_record import uploaded_record
from pyracast.notifications.jobs import process_notification
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from tests.support.domain import NOW
from tests.support.forecast_replay import HOUR
from tests.support.method_email import TODAY, TOMORROW
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, links
from tests.support.production_changes import provider
from tests.support.updated_forecast_mail import Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
ADVICE = {
    "en": "The last production record is from 27 October. "
    "Upload a new file to keep the forecast close.",
    "tr": "Son üretim kayd\u0131 27 Ekim. Yeni dosyay\u0131 yüklerseniz tahmin yeniden güçlenir.",
}
UPLOAD = {"en": "Upload production file", "tr": "Üretim dosyas\u0131 yükle"}


def _plant(morning: Morning) -> Plant:
    return Plant.objects.select_related("region", "current_configuration").get(
        pk=morning.facts.plant_id
    )


def _upload(
    morning: Morning, day: date, *, quality: str = "valid", code_run: int | None = None
) -> None:
    plant = _plant(morning)
    configuration = plant.current_configuration
    assert configuration is not None
    noon = local_day_bounds(day, "Europe/Istanbul")[0] + 12 * HOUR
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        code_run=configuration.code_run if code_run is None else code_run,
        measurement_basis=configuration.measurement_basis,
        starts_at=noon,
        ends_at=noon + HOUR,
        energy_mwh=10,
        quality=quality,
        source="file",
        recorded_by=morning.system.member,
    )


def old_production_day(plant: Plant, now: datetime) -> date | None:
    record = uploaded_record(plant, now)
    return record.old_day if record else None


def _on(day: date) -> datetime:
    return datetime.combine(day, time(6, 30), UTC)


def _forecast(morning: Morning, day: date) -> dict[str, Any]:
    client = Client()
    client.force_login(morning.system.member)
    region = morning.system.region
    response = client.get(
        f"/api/tenants/{region.tenant_id}/regions/{region.pk}/plants/{morning.facts.plant_id}/forecast/",
        {"date": day.isoformat()},
    )
    assert response.status_code == 200
    return dict(response.json())


@pytest.mark.parametrize(
    ("newest", "today", "old"),
    [
        (date(2026, 12, 1), date(2026, 12, 14), False),
        (date(2026, 12, 1), date(2026, 12, 15), True),
        (date(2026, 6, 5), date(2026, 6, 14), False),
        (date(2026, 6, 5), date(2026, 6, 15), True),
        (date(2026, 5, 20), date(2026, 5, 31), False),
        (date(2026, 5, 20), date(2026, 6, 1), True),
        (date(2026, 9, 20), date(2026, 10, 1), True),
        (date(2026, 9, 21), date(2026, 10, 1), False),
    ],
)
def test_a_record_is_old_after_two_weeks_and_after_ten_days_in_summer(
    morning: Morning, newest: date, today: date, old: bool
) -> None:
    _upload(morning, newest)
    assert old_production_day(_plant(morning), _on(today)) == (newest if old else None)


def test_only_accepted_readings_make_the_record_newer(morning: Morning) -> None:
    newest = TODAY - 14 * DAY
    assert old_production_day(_plant(morning), SLOT) is None
    _upload(morning, newest)
    _upload(morning, TODAY - 2 * DAY, quality="invalid")
    assert old_production_day(_plant(morning), SLOT) == newest
    _upload(morning, TODAY - DAY)
    assert old_production_day(_plant(morning), SLOT) is None


def test_a_plant_with_an_automatic_meter_is_never_asked(morning: Morning) -> None:
    _upload(morning, TODAY - 30 * DAY)
    connection = provider(morning.system, _plant(morning))
    assert old_production_day(_plant(morning), SLOT) is None
    connection.enabled, connection.reconnect_required = False, True
    connection.save()
    assert old_production_day(_plant(morning), SLOT) is None
    connection.reconnect_required = False
    connection.save()
    assert old_production_day(_plant(morning), SLOT) == TODAY - 30 * DAY


@pytest.mark.parametrize("earlier_run", [0, 1])
def test_a_reading_marked_invalid_under_a_later_plant_code_hides_the_earlier_one(
    morning: Morning, earlier_run: int
) -> None:
    PlantConfiguration.objects.filter(plant_id=morning.facts.plant_id).update(
        code_run=2, eic="40X000000000001R"
    )
    newest = TODAY - 20 * DAY
    _upload(morning, newest, code_run=earlier_run)
    _upload(morning, TODAY - 2 * DAY, code_run=earlier_run)
    assert old_production_day(_plant(morning), SLOT) is None
    _upload(morning, TODAY - 2 * DAY, quality="invalid", code_run=2)
    assert old_production_day(_plant(morning), SLOT) == newest


def test_a_market_connection_does_not_count_for_production_measured_at_the_inverters(
    morning: Morning,
) -> None:
    PlantConfiguration.objects.filter(plant_id=morning.facts.plant_id).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    _upload(morning, TODAY - 30 * DAY)
    provider(morning.system, _plant(morning))
    assert old_production_day(_plant(morning), SLOT) == TODAY - 30 * DAY


def test_a_plant_is_not_asked_while_it_stands_still(morning: Morning) -> None:
    newest = TODAY - 20 * DAY
    _upload(morning, newest)
    stop = morning.outage(NOW, since=TODAY - DAY)
    assert old_production_day(_plant(morning), SLOT) is None
    finish_incident(
        Member(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.facts.plant_id,
        incident_id=stop.pk,
        expected_revision=stop.revision,
        cancel=True,
    )
    assert old_production_day(_plant(morning), SLOT) == newest


def test_an_unreadable_outage_of_today_costs_the_page_only_the_line(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    morning.publish(SLOT - HOUR)
    _upload(morning, TODAY - 20 * DAY)
    stop = morning.outage(SLOT, since=TODAY - DAY)
    ends_at = local_day_bounds(TODAY, "Europe/Istanbul")[1]
    PlantIncident.objects.filter(pk=stop.pk).update(ends_at=ends_at)
    IncidentRevision.objects.filter(incident=stop).update(snapshot={})
    Plant.objects.filter(pk=morning.facts.plant_id).update(forecast_updates_dirty_since=None)

    forecast = _forecast(morning, TOMORROW)

    assert forecast["result"] is not None
    assert forecast["old_production_day"] is None
    assert "step=old_production" in caplog.text


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_mail_and_the_page_name_the_old_record_in_one_place(
    morning: Morning, language: str
) -> None:
    newest = TODAY - 14 * DAY
    morning.configure(NOW, language=language)
    morning.patch.setattr(issue_basis, "latest_usable_production_day", lambda *_, **__: newest)
    morning.publish(SLOT - HOUR)
    _upload(morning, newest)

    morning.sent()

    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    html = str(message.alternatives[0][0])
    region = morning.system.region
    address = f"/app/w/{region.tenant_id}/plants/{region.pk}/production/#production-import"
    assert f"{ADVICE[language]}\n{UPLOAD[language]}:\n" in str(message.body)
    assert unescape(html).count(ADVICE[language]) == 1
    assert [link.endswith(address) for link in links(html)].count(True) == 1
    for text in (str(message.body), unescape(html)):
        assert "Latest usable production" not in text
        assert "Son kullan\u0131labilir üretim" not in text
    assert _forecast(morning, TOMORROW)["old_production_day"] == newest.isoformat()
    assert _forecast(morning, TODAY - DAY)["old_production_day"] is None


def test_the_mail_of_the_day_before_the_limit_does_not_ask(morning: Morning) -> None:
    morning.publish(SLOT - HOUR)
    _upload(morning, TODAY - 13 * DAY)
    morning.sent()
    assert "production record" not in str(mail.outbox[-1].body)
    assert "/production/" not in str(mail.outbox[-1].body)
    assert _forecast(morning, TOMORROW)["old_production_day"] is None


WARNING = {
    "en": "The forecast is corrected with production up to that day.",
    "tr": "Tahmin o tarihe kadarki üretimle düzeltiliyor.",
}


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("age", [5, 13, 14])
@pytest.mark.parametrize("metered", [False, True])
def test_only_a_plant_with_a_meter_is_warned_before_its_record_is_old(
    morning: Morning, language: str, age: int, metered: bool
) -> None:
    newest = TODAY - age * DAY
    morning.configure(NOW, language=language)
    morning.patch.setattr(issue_basis, "latest_usable_production_day", lambda *_, **__: newest)
    _upload(morning, newest)
    if metered:
        provider(morning.system, _plant(morning))
    morning.publish(SLOT - HOUR)

    morning.sent()

    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    asked = not metered and age == 14
    for text in (str(message.body), unescape(str(message.alternatives[0][0]))):
        assert (WARNING[language] in text) is metered
        assert (UPLOAD[language] in text) is asked
    forecast = _forecast(morning, TOMORROW)
    assert forecast["forecast_basis"]["latest_usable_production_day"] == newest.isoformat()
    assert forecast["production_by_upload"] is not metered
    assert forecast["old_production_day"] == (newest.isoformat() if asked else None)
    assert _forecast(morning, TODAY - DAY)["production_by_upload"] is False


def test_a_record_that_a_meter_left_behind_keeps_the_warning(morning: Morning) -> None:
    latest = TODAY - 5 * DAY
    morning.patch.setattr(issue_basis, "latest_usable_production_day", lambda *_, **__: latest)
    morning.publish(SLOT - HOUR)
    morning.sent()
    assert WARNING["en"] in str(mail.outbox[-1].body)
    assert _forecast(morning, TOMORROW)["production_by_upload"] is False


def test_a_meter_connected_before_a_retry_brings_the_warning_into_the_mail(
    morning: Morning,
) -> None:
    newest = TODAY - 5 * DAY
    morning.patch.setattr(issue_basis, "latest_usable_production_day", lambda *_, **__: newest)
    _upload(morning, newest)
    issue = morning.publish(SLOT - HOUR)
    row = morning.regular()

    def refuse(message: EmailMessage) -> None:
        raise NotSentError

    with replying(refuse):
        assert not process_notification(row.pk, SLOT)
    row.refresh_from_db()
    assert row.prepared_message is not None
    assert WARNING["en"] not in row.prepared_message["body"]

    provider(morning.system, _plant(morning))
    morning.outage(row.available_at)
    Plant.objects.filter(pk=morning.facts.plant_id).update(forecast_updates_dirty_since=None)
    assert process_notification(row.pk, row.available_at)

    row.refresh_from_db()
    assert row.method_issue_id == issue.pk
    assert WARNING["en"] in str(mail.outbox[-1].body)
