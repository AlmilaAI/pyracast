from collections.abc import Callable
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.paginator import Paginator
from django.db.models import Model, QuerySet
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from dramatiq.brokers.rabbitmq import RabbitmqBroker
from dramatiq.common import xq_name

from pyracast.accounts.models import UserLanguagePreference
from pyracast.metering.models import EpiasCollectionJob, OfficialIncident, OfficialResource
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.orchestration.kinds import QUEUES
from pyracast.orchestration.models import DispatcherPhase, DispatcherStatus
from pyracast.plants.models import Plant, ProductionImportJob
from pyracast.platform_admin import operations_page
from tests.support.api import verified_admin
from tests.support.budgets import assert_scale_invariant
from tests.support.delivery_health import NOW
from tests.support.domain import System, make_system
from tests.support.metering import connected
from tests.support.plant_operations import make_plant
from tests.support.rabbitmq import install_fake_rabbitmq

pytestmark = pytest.mark.django_db(transaction=True)
TURKISH = {
    "Running": "Çal\u0131ş\u0131yor",
    "Outage detection": "Kesinti tespiti",
    "Plant preparation": "Santral haz\u0131rl\u0131ğ\u0131",
    "Background work": "Arka plan işleri",
    "Workers": "Arka plan işleri",
    "Queues": "Kuyruklar",
    "Dead letters": "Teslim edilemeyen mesajlar",
    "Message broker could not be read; queue counts are not shown.": (
        "Mesaj kuyruğu okunamad\u0131; kuyruk say\u0131lar\u0131 gösterilmiyor."
    ),
    "Message broker not answering": "Mesaj kuyru\u011fu yan\u0131t vermiyor",
    "Missing message queues": "Eksik mesaj kuyruklar\u0131",
    "Not declared": "Tan\u0131mlanmam\u0131\u015f",
    "(Türkiye time)": "(Türkiye saati)",
    "Checked at": "Kontrol zaman\u0131",
    "No plants currently match this check.": "Bu kontrole şu anda uyan santral yok.",
    "Showing 1\u20132 of 2": "2 kay\u0131ttan 1\u20132 gösteriliyor",
    "Showing 1\u20135 of 5": "5 kay\u0131ttan 1\u20135 gösteriliyor",
    "Show all work": "Tüm işleri göster",
    "All work.": "Tüm işler.",
    "Show recent and open work": "Yak\u0131n zamandaki ve aç\u0131k işleri göster",
    "Work of the last 24 hours and all open work.": "Son 24 saatin işleri ve tüm aç\u0131k işler.",
}


def local(moment: datetime) -> str:
    return timezone.localtime(moment, ZoneInfo("Europe/Istanbul")).isoformat()


def console(language: str) -> Client:
    client, user = verified_admin()
    if language == "tr":
        UserLanguagePreference.objects.create(user=user, language="tr")
    return client


def text(language: str, english: str) -> str:
    return TURKISH[english] if language == "tr" else english


def dispatched(**fields: Any) -> None:
    for phase in DispatcherPhase.values:
        DispatcherStatus.objects.update_or_create(
            phase=phase,
            defaults={"attempted_at": NOW, "succeeded_at": NOW, "last_error": "", **fields},
        )


class Channel:
    def __init__(self, dead: int = 3) -> None:
        self.dead = dead

    def queue_declare(self, queue: str, passive: bool = False) -> SimpleNamespace:
        counts = {"epias": (7, 1), "epias.XQ": (self.dead, 0)}.get(queue, (0, 0))
        return SimpleNamespace(
            method=SimpleNamespace(message_count=counts[0], consumer_count=counts[1])
        )


class Broker:
    channel = Channel()

    def close(self) -> None:
        pass


def broker(monkeypatch: pytest.MonkeyPatch, reachable: bool) -> None:
    def make() -> Broker:
        if not reachable:
            raise ImproperlyConfigured("no broker in this test")
        return Broker()

    monkeypatch.setattr("pyracast.background.broker.make_broker", make)


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_workers_panel_shows_phases_and_queues(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=True)
    make_system(approved=True)
    dispatched(duration_ms=1250, published=4)
    client = console(language)

    page = client.get("/admin/operations/")

    content = page.content.decode()
    for english in ("Workers", "Queues", "Dead letters"):
        assert text(language, english) in content, english
    assert "1250 ms" not in content
    assert text(language, "Running") in content
    assert page.context["broker"].reachable is True
    assert [
        (queue.queue, queue.messages, queue.consumers, queue.dead_letters)
        for queue in page.context["broker"].queues
    ] == [
        ("notifications", 0, 0, 0),
        ("epias", 7, 1, 3),
        ("method", 0, 0, 0),
        ("retrospective", 0, 0, 0),
        ("outages", 0, 0, 0),
        ("outreach", 0, 0, 0),
        ("links", 0, 0, 0),
    ]
    for phase in ("Plant preparation", "Background work", "Outage detection"):
        assert f">{text(language, phase)}</th>" in content
    assert page.context["health_summary"].checks == ()
    assert [check.key for check in page.context["history_checks"]] == ["dead_letters"]

    broker(monkeypatch, reachable=False)
    page = client.get("/admin/operations/")
    content = page.content.decode()
    assert (
        text(language, "Message broker could not be read; queue counts are not shown.") in content
    )
    assert [check.key for check in page.context["health_summary"].checks] == ["broker"]
    assert text(language, "Message broker not answering") in content
    assert text(language, "Running") not in content


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_queue_the_broker_has_not_declared_is_named_while_the_other_queues_show_their_counts(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    rabbitmq = install_fake_rabbitmq(monkeypatch)
    declared = [queue for queue in QUEUES if queue != "outages"]
    rabbitmq.declare(*declared, *(xq_name(queue) for queue in declared))
    rabbitmq.queues["epias"].append(b"waiting")
    rabbitmq.consumers["epias"] = 1
    monkeypatch.setattr(
        "pyracast.background.broker.make_broker",
        lambda: RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True),
    )
    make_system(approved=True)
    dispatched()

    page = console(language).get("/admin/operations/")

    content = page.content.decode()
    checks = page.context["health_summary"].checks
    assert [(check.key, check.count) for check in checks] == [("missing_queues", 1)]
    assert text(language, "Missing message queues") in content
    assert text(language, "Not declared") in content
    assert [
        (queue.queue, queue.messages, queue.dead_letters, queue.missing)
        for queue in page.context["broker"].queues
    ] == [
        ("notifications", 0, 0, False),
        ("epias", 1, 0, False),
        ("method", 0, 0, False),
        ("retrospective", 0, 0, False),
        ("outages", None, None, True),
        ("outreach", 0, 0, False),
        ("links", 0, 0, False),
    ]
    assert rabbitmq.attempts == 1


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_check_without_matching_plants_shows_an_empty_filtered_list(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    make_system(approved=True)
    dispatched()
    client = console(language)

    page = client.get("/admin/plants/?issue=weather_unreadable")

    assert page.context["health_filter"].key == "weather_unreadable"
    assert page.context["plants"] == []
    assert text(language, "No plants currently match this check.") in page.content.decode()


def test_each_console_page_accepts_only_its_own_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    system = make_system(approved=True)
    dispatched()
    client = console("en")

    operations = client.get("/admin/operations/?issue=weather_unreadable")
    assert operations.context["health_filter"] is None
    assert operations.context["show_deliveries"] is True
    assert operations.context["show_dispatch"] is True
    plants = client.get("/admin/plants/?issue=failed_notifications")
    assert plants.context["health_filter"] is None
    assert [plant.id for plant in plants.context["plants"]] == [system.region.pk]
    assert client.get("/admin/plants/?issue=not_a_check").context["health_filter"] is None


def test_a_filtered_operations_section_says_how_many_rows_it_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    system = make_system(approved=True)
    dispatched()
    failed_deliveries(system, 25, NOW)
    client = console("en")

    page = client.get("/admin/operations/?issue=failed_notifications")

    assert len(page.context["deliveries"]) == 20
    assert "Showing 1\u201320 of 25" in page.content.decode()

    second = client.get("/admin/operations/?issue=failed_notifications&deliveries_page=2")

    assert len(second.context["deliveries"]) == 5
    content = second.content.decode()
    assert "Showing 21\u201325 of 25" in content
    assert 'href="?issue=failed_notifications&amp;deliveries_page=1"' in content
    assert "deliveries_page=3" not in content


def failed_deliveries(system: System, count: int, newest: datetime) -> None:
    schedule, _ = ReminderSchedule.objects.get_or_create(
        region=system.region, defaults={"effective_from": NOW - timedelta(days=3)}
    )
    for index in range(count):
        scheduled_for = newest - timedelta(microseconds=index)
        NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.region.revision,
            scheduled_for=scheduled_for,
            preparation_deadline=scheduled_for + PREPARATION_GRACE,
            available_at=scheduled_for,
            status="failed",
        )


@pytest.mark.parametrize("language", ["en", "tr"])
def test_operations_lists_show_the_last_24_hours_until_all_work_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    system = make_system(approved=True)
    dispatched()
    failed_deliveries(system, 2, NOW - timedelta(hours=24) + timedelta(microseconds=1))
    failed_deliveries(system, 3, NOW - timedelta(hours=24, microseconds=1))
    client = console(language)

    recent = client.get("/admin/operations/")

    assert recent.context["deliveries_page"].paginator.count == 2
    content = recent.content.decode()
    assert text(language, "Showing 1\u20132 of 2") in content
    assert text(language, "Show all work") in content
    assert text(language, "Work of the last 24 hours and all open work.") not in content
    assert 'href="/admin/operations/?window=all"' in content

    everything = client.get("/admin/operations/?window=all&deliveries_page=1")

    assert everything.context["deliveries_page"].paginator.count == 5
    content = everything.content.decode()
    assert text(language, "Showing 1\u20135 of 5") in content
    assert text(language, "All work.") in content
    assert text(language, "Show recent and open work") in content
    assert 'href="/admin/operations/"' in content


def test_a_selected_check_lists_its_rows_whatever_their_age(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    system = make_system(approved=True)
    dispatched()
    old = NOW - timedelta(hours=30)
    delivery = NotificationDelivery.objects.create(
        schedule=ReminderSchedule.objects.create(region=system.region, effective_from=old),
        region_revision=system.region.revision,
        scheduled_for=old,
        preparation_deadline=old + PREPARATION_GRACE,
        available_at=old,
    )
    client = console("en")

    page = client.get("/admin/operations/?issue=overdue_notifications")

    assert [row["id"] for row in page.context["deliveries"]] == [delivery.pk]
    assert "Show all work" not in page.content.decode()


def old_deliveries(system: System, _plant: Plant, old: datetime) -> list[int]:
    schedule = ReminderSchedule.objects.create(
        region=system.region, effective_from=old - timedelta(days=1)
    )
    return [
        NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.region.revision,
            scheduled_for=old + timedelta(minutes=index),
            preparation_deadline=old + PREPARATION_GRACE,
            available_at=old,
            status=status,
            last_error=error,
        ).pk
        for index, (status, error) in enumerate(
            (("uncertain", ""), ("cancelled", "cancelled_by_settings_change"))
        )
    ]


def old_metering(_system: System, _plant: Plant, old: datetime) -> list[int]:
    # A job awaiting publication is never claimed again; a later night's job asks EPİAŞ anew.
    jobs = list(EpiasCollectionJob.objects.order_by("pk").values_list("pk", flat=True)[:2])
    for index, (status, error) in enumerate(
        (("pending", ""), ("awaiting_publication", "unpublished_data"))
    ):
        EpiasCollectionJob.objects.filter(pk=jobs[index]).update(
            status=status, last_error=error, scheduled_for=old + timedelta(minutes=index)
        )
    return jobs


@pytest.mark.parametrize(
    ("scope", "rows"),
    [
        ("deliveries", old_deliveries),
        ("metering", old_metering),
    ],
)
def test_open_work_older_than_a_day_stays_listed_until_it_ends(
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    rows: Callable[[System, Plant, datetime], list[int]],
) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    dispatched()
    open_row, finished = rows(system, plant, NOW - timedelta(hours=48))

    page = console("en").get("/admin/operations/")

    listed = set(page.context[f"{scope}_page"].paginator.object_list.values_list("pk", flat=True))
    assert open_row in listed
    assert finished not in listed
    assert page.context["work_window"] == "recent"


def test_a_filtered_operations_page_reads_only_the_list_it_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paged: list[type[Model]] = []

    def recorded(object_list: QuerySet[Any], *args: Any) -> Any:
        paged.append(object_list.model)
        return Paginator(object_list, *args)

    monkeypatch.setattr(operations_page, "Paginator", recorded)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    make_system(approved=True)
    dispatched()
    client = console("en")

    client.get("/admin/operations/?issue=failed_notifications")
    assert paged == [NotificationDelivery]

    paged.clear()
    client.get("/admin/operations/")
    assert len(paged) == 5
    assert set(paged) == {
        NotificationDelivery,
        EpiasCollectionJob,
        ProductionImportJob,
        OfficialIncident,
        OfficialResource,
    }


def test_the_dispatch_check_lists_no_work_and_so_offers_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    make_system(approved=True)
    dispatched()
    record_dispatch_phase("notifications", NOW, "OperationalError")

    page = console("en").get("/admin/operations/?issue=dispatch")

    content = page.content.decode()
    assert page.context["show_dispatch"] is True
    assert page.context["work_window"] == ""
    assert "Show all work" not in content


def test_the_window_links_keep_the_rest_of_the_query_and_start_each_list_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    make_system(approved=True)
    dispatched()
    client = console("en")

    recent = client.get("/admin/operations/?issue=overdue_market_acquisitions&metering_page=2")
    assert 'href="/admin/operations/?issue=overdue_market_acquisitions&amp;window=all"' in (
        recent.content.decode()
    )

    everything = client.get(
        "/admin/operations/?issue=overdue_market_acquisitions&window=all&deliveries_page=2"
    )
    assert (
        'href="/admin/operations/?issue=overdue_market_acquisitions"' in everything.content.decode()
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("query", ["", "?window=all&metering_page=2&deliveries_page=x"])
def test_the_operations_page_reads_a_fixed_number_of_statements_whatever_it_lists(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    system, _ = make_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    dispatched()
    client = console("en")

    def seed(count: int) -> None:
        listed = NotificationDelivery.objects.count()
        failed_deliveries(system, count, NOW - timedelta(minutes=1, seconds=listed))

    assert_scale_invariant(
        seed, lambda: client.get(f"/admin/operations/{query}"), small=1, large=30
    )


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_healthy_panel_says_when_it_was_checked(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=True)
    monkeypatch.setattr(Broker, "channel", Channel(dead=0))
    make_system(approved=True)
    dispatched()
    client = console(language)

    page = client.get("/admin/")

    assert page.context["health_summary"].checks == ()
    content = page.content.decode()
    assert text(language, "Checked at") in content
    assert f'datetime="{local(NOW)}"' in content
    assert content.count(text(language, "(Türkiye time)")) == 1


def test_a_stopped_message_broker_is_an_alarm_on_the_overview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    broker(monkeypatch, reachable=False)
    dispatched()

    page = console("en").get("/admin/")

    summary = page.context["health_summary"]
    assert [check.key for check in summary.checks] == ["broker"]
    assert summary.tone == "attention"
    assert 'href="/admin/operations/#queues-title"' in page.content.decode()


WAITING_STEP_TEXTS = {
    "en": ("Steps waiting for you", "Review affected plants", "Check the plant code"),
    "tr": (
        "Sizi bekleyen ad\u0131mlar",
        "İlgili santralleri aç",
        "Santral kodunu kontrol edin",
    ),
}


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_health_panel_names_the_steps_waiting_and_the_plant_list_links_each_step(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    from pyracast.metering.models import LookupOutcome, PlantCodeProposal

    system, plant = make_plant(monkeypatch)
    PlantCodeProposal.objects.create(
        plant=plant,
        eic="48W0000000001234",
        available_at=NOW,
        outcome=LookupOutcome.NOT_FOUND,
    )
    label, action, step = WAITING_STEP_TEXTS[language]
    client = console(language)
    listed_url = "/admin/plants/?issue=steps_waiting_for_platform_admin"

    (item,) = [
        check
        for check in client.get("/admin/operations/").context["health_summary"].checks
        if check.key == "steps_waiting_for_platform_admin"
    ]
    page = client.get(listed_url)

    assert (item.label, item.count, item.category) == (label, 1, "waiting")
    assert (item.action_url, item.action_label) == (listed_url, action)
    assert [row.id for row in page.context["plants"]] == [system.region.pk]
    target = reverse(
        "admin:workspace_plant", args=(system.region.pk,), fragment="production-data-title"
    )
    assert f'<a class="text-link" href="{target}">{step}</a>' in page.content.decode()
