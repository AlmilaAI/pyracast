from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import ActedBy, Member
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import finish_incident
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import issue_basis, production_record
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.preparation import ProductionDays, compose
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.regions.models import Region
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.forecast_replay import HOUR
from tests.support.immutable_rows import replace_rows
from tests.support.method_email import TODAY, TOMORROW
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, links
from tests.support.production_changes import provider
from tests.support.provisional_measurements import acquisition
from tests.support.updated_forecast_mail import DUE, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
ADVICE = {
    "en": "The last production record is from 27 October. "
    "Upload the current production file; the forecast adjusts to the new production.",
    "tr": "Son üretim kayd\u0131 27 Ekim. Güncel üretim dosyas\u0131n\u0131 yükleyin; "
    "tahmin yeni üretime göre ayarlan\u0131r.",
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


def old_production_day(plant: Plant, now: datetime) -> date | None:
    return production_record.production_record(plant, now).old_day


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


@pytest.mark.parametrize(
    ("cause", "metered_age", "old_age"),
    [
        (DisconnectCause.BIN, 13, None),
        (DisconnectCause.BIN, 14, 14),
        (DisconnectCause.CODE_REMOVED, 13, 30),
    ],
)
def test_the_newest_reading_the_forecast_learns_from_dates_the_record_of_an_ended_meter(
    morning: Morning, cause: DisconnectCause, metered_age: int, old_age: int | None
) -> None:
    _upload(morning, TODAY - 30 * DAY)
    plant = _plant(morning)
    configuration = plant.current_configuration
    assert configuration is not None
    connection = provider(morning.system, plant)
    acquisition((configuration, connection), day=TODAY - metered_age * DAY)
    not_over_yet: list[str | None] = [None] * 12 + ["26"] * 12
    acquisition(
        (configuration, connection),
        day=TODAY,
        values=not_over_yet,
        collected_at=SLOT,
        available_at=SLOT,
    )
    connection.disable(
        by=ActedBy(None, ActingRole.PLATFORM),
        cause=cause,
        require_reconnect=cause == DisconnectCause.BIN,
    )

    record = production_record.production_record(_plant(morning), SLOT)

    assert record.source is production_record.RecordSource.UPLOAD
    assert record.old_day == (TODAY - old_age * DAY if old_age else None)


@pytest.mark.parametrize("earlier_run", [0, 1])
def test_a_reading_marked_invalid_under_a_later_plant_code_hides_the_earlier_one(
    morning: Morning, earlier_run: int
) -> None:
    replace_rows(
        PlantConfiguration.objects.filter(plant_id=morning.facts.plant_id),
        code_run=2,
        eic="40X000000000001R",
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
    replace_rows(
        PlantConfiguration.objects.filter(plant_id=morning.facts.plant_id),
        measurement_basis=MeasurementBasis.AC_GENERATION,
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


def test_a_plant_is_not_asked_while_its_confirmed_file_is_being_saved(morning: Morning) -> None:
    newest = TODAY - 20 * DAY
    morning.publish(SLOT - HOUR)
    _upload(morning, newest)
    plant = _plant(morning)
    configuration = plant.current_configuration
    assert configuration is not None
    file = ProductionImportJob.objects.create(
        plant=plant,
        configuration=configuration,
        actor=morning.system.member,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        capacity_revision=1,
        file_name="meter.csv",
        file_sha256="f" * 64,
        file_bytes=b"x",
        file_size=1,
        file_format="csv",
        status="review",
        cutoff_at=SLOT,
        available_at=SLOT,
        expires_at=SLOT + DAY,
    )
    assert old_production_day(plant, SLOT) == newest
    ProductionImportJob.objects.filter(pk=file.pk).update(status="queued", confirmed_at=SLOT)

    morning.sent()

    assert "production record" not in str(mail.outbox[-1].body)
    assert "/production/" not in str(mail.outbox[-1].body)
    assert _forecast(morning, TOMORROW)["old_production_day"] is None
    ProductionImportJob.objects.filter(pk=file.pk).update(
        status="succeeded", finished_at=SLOT, file_bytes=None
    )
    assert old_production_day(plant, SLOT) == newest


def test_damage_on_the_requested_day_cannot_be_skipped(morning: Morning) -> None:
    from pyracast.plants.day_overlays import known_by_day
    from pyracast.stored_data import DamagedStoredDataError

    stop = morning.outage(SLOT, since=TODAY - DAY)
    replace_rows(IncidentRevision.objects.filter(incident=stop), snapshot={})
    for day in (TODAY, TOMORROW):
        with pytest.raises(DamagedStoredDataError):
            known_by_day(_plant(morning), [day], SLOT, {})


def test_an_unreadable_outage_of_today_costs_the_page_only_the_line(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    morning.publish(SLOT - HOUR)
    _upload(morning, TODAY - 20 * DAY)
    stop = morning.outage(SLOT, since=TODAY - DAY)
    ends_at = local_day_bounds(TODAY, "Europe/Istanbul")[1]
    PlantIncident.objects.filter(pk=stop.pk).update(ends_at=ends_at)
    replace_rows(IncidentRevision.objects.filter(incident=stop), snapshot={})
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


WARNING = {
    "en": "The forecast updates automatically as new production data arrives.",
    "tr": "Yeni üretim verisi geldikçe tahmin otomatik güncellenir.",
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
def test_a_failed_read_is_not_taken_for_a_meter(morning: Morning, table: str, answer: str) -> None:
    _upload(morning, TODAY - 5 * DAY)
    with _answering(table, answer):
        record = production_record.production_record(_plant(morning), SLOT)
    assert record is production_record.UNREAD


@pytest.mark.parametrize(("table", "answer"), UNREADABLE)
def test_an_unreadable_record_costs_the_page_only_the_line(
    morning: Morning, caplog: pytest.LogCaptureFixture, table: str, answer: str
) -> None:
    morning.publish(SLOT - HOUR)
    _upload(morning, TODAY - 14 * DAY)
    morning.at(SLOT)
    expected = _forecast(morning, TOMORROW)
    old_day = expected.pop("old_production_day")
    by_upload = expected.pop("production_by_upload")
    assert old_day
    assert by_upload
    readable = not expected.pop("readings_unavailable")
    assert readable

    with _answering(table, answer):
        forecast = _forecast(morning, TOMORROW)

    old_day = forecast.pop("old_production_day")
    by_upload = forecast.pop("production_by_upload")
    assert old_day is None
    assert by_upload is False
    unreadable = forecast.pop("readings_unavailable")
    assert unreadable
    assert forecast == expected
    assert caplog.text.count("old_production_read_failed") == 1


def test_the_console_names_the_last_record_of_a_mailed_plant_and_raises_no_alarm(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = _plant(morning)
    _upload(morning, TODAY - 30 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    console, _ = verified_admin()
    url = reverse("admin:index")
    line = "The last production record is from"

    page = console.get(url)
    text = page.content.decode()
    last = date_format(TODAY - 30 * DAY, "j M Y")
    assert f"{line} {last}." in text
    assert "ask for a new production file" in text
    assert reverse("admin:workspace_plant", args=(plant.region_id,)) in text
    alarms = page.context["health"].alarms

    _upload(morning, TODAY - DAY)
    page = console.get(url)
    assert line not in page.content.decode()
    assert page.context["health"].alarms == alarms

    ProductionObservation.objects.filter(starts_at__gte=SLOT - 3 * DAY).delete()
    assert line in console.get(url).content.decode()
    Region.objects.update(delivery_ends_at=SLOT)
    assert line not in console.get(url).content.decode()
    Region.objects.update(delivery_ends_at=None)
    ReminderSchedule.objects.update(enabled=False)
    assert line not in console.get(url).content.decode()


def test_plants_with_a_live_meter_cost_the_overview_no_read_each(morning: Morning) -> None:
    _upload(morning, TODAY - 30 * DAY)
    provider(morning.system, _plant(morning))
    with CaptureQueriesContext(connection) as queries:
        assert production_record.old_upload_days(Plant.objects.all(), SLOT) == {}
    assert len(queries) == 1
