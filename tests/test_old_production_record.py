from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import connection
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import finish_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import issue_basis, production_record
from pyracast.method_forecasts.production_record import old_production_day
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.preparation import ProductionDays, compose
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
from tests.support.notifications import SLOT, links
from tests.support.production_changes import provider
from tests.support.updated_forecast_mail import DUE, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
ADVICE = {
    "en": "The last production record is from 27 October. "
    "Upload a new file to keep the forecast close.",
    "tr": "Son üretim kayd\u0131 27 Ekim. Yeni dosyay\u0131 yüklerseniz tahmin yeniden güçlenir.",
}
UPLOAD = {"en": "Upload production file", "tr": "Üretim dosyas\u0131 yükle"}


READINGS = 'FROM "plants_productionobservation"'
CONNECTION = 'FROM "metering_epiasconnection"'
UNREADABLE = [
    pytest.param(READINGS, "SELECT 1 / 0", id="readings-refused"),
    pytest.param(CONNECTION, "SELECT 1 / 0", id="meter-connection-refused"),
    pytest.param(READINGS, "SELECT pg_sleep(5)", id="time-limit"),
]
SESSION_LOST = pytest.param(
    READINGS, "SELECT pg_terminate_backend(pg_backend_pid())", id="database-session-lost"
)


@contextmanager
def _answering(table: str, answer: str) -> Iterator[None]:
    """The database itself runs `answer` for every statement that reads `table`."""

    def run(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        return (
            execute(answer, None, many, context)
            if table in sql
            else execute(sql, params, many, context)
        )

    limit = patch.object(production_record, "READ_LIMIT", timedelta(milliseconds=200))
    with limit, connection.execute_wrapper(run):
        yield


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
    assert caplog.text.count("old_production_read_failed") == 1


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


@pytest.mark.parametrize(("table", "answer"), [*UNREADABLE, SESSION_LOST])
@pytest.mark.parametrize("update", [False, True])
def test_an_unreadable_record_costs_the_mail_only_the_line(
    morning: Morning, caplog: pytest.LogCaptureFixture, table: str, answer: str, update: bool
) -> None:
    newest = TODAY - 14 * DAY
    morning.patch.setattr(issue_basis, "latest_usable_production_day", lambda *_, **__: newest)
    _upload(morning, newest)
    if update:
        row, at = morning.change(), DUE
    else:
        morning.publish(SLOT - HOUR)
        row, at = morning.regular(), SLOT
    caplog.clear()

    with _answering(table, answer):
        assert process_notification(row.pk, at)

    row.refresh_from_db()
    assert (row.status, row.attempts, row.is_update) == ("sent", 1, update)
    assert row.prepared_message is not None
    assert row.method_issue_id is not None
    latest = {(row.method_issue_id, row.method_issue_version_id): newest.isoformat()}
    without_line = compose(row, at, production=ProductionDays(latest)).context
    sent = row.prepared_message["report_context"]
    assert "old_production_day" not in sent
    assert {**sent, **without_line} == sent
    body = str(mail.outbox[-1].body)
    assert "Latest usable production: 27" in body
    assert ADVICE["en"] not in body
    assert caplog.text.count("old_production_read_failed") == 1


@pytest.mark.parametrize(("table", "answer"), UNREADABLE)
def test_an_unreadable_record_costs_the_page_only_the_line(
    morning: Morning, caplog: pytest.LogCaptureFixture, table: str, answer: str
) -> None:
    morning.publish(SLOT - HOUR)
    _upload(morning, TODAY - 14 * DAY)
    morning.at(SLOT)
    expected = _forecast(morning, TOMORROW)
    assert expected.pop("old_production_day")

    with _answering(table, answer):
        forecast = _forecast(morning, TOMORROW)

    assert forecast.pop("old_production_day") is None
    assert forecast == expected
    assert caplog.text.count("old_production_read_failed") == 1
