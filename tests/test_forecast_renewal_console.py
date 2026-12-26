import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from html import unescape
from threading import Barrier
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import DatabaseError, connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import Member
from pyracast.errors import ConflictError, ErrorCode
from pyracast.method_forecasts import retrospective as retrospective_reads
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import day_ahead_slot, start_retrospective
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.platform_admin import forecast_renewal
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.api import expired_admin, verified_admin
from tests.support.centre_weather import keep_point_history_gaps
from tests.support.domain import System, make_system
from tests.support.method_issues import VERSION, capacity_of, enroll
from tests.support.retrospective import NOW, TIMES, held_issue, retrospective_plant
from tests.support.trash_operations import sibling_plant
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)

STEP = timedelta(days=1)
OLD = "open-blend-v5"
FIRST = date(2026, 11, 10)
DAYS = [FIRST + offset * STEP for offset in range(5)]
OPERATIONS = "admin:workspace_operations"

type Site = tuple[System, Plant, PlantMethodFacts]


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    system, plant, facts = retrospective_plant(monkeypatch)
    weather_feed(plant, entry_complete_at=NOW, recent_entry_complete_at=NOW)
    keep_point_history_gaps(plant.region.latitude, plant.region.longitude, NOW)
    return system, plant, facts


@pytest.fixture
def client() -> Client:
    return verified_admin()[0]


def stored(facts: PlantMethodFacts, *days: date, version: str = OLD) -> None:
    for day in days:
        held_issue(facts, day=day, slot=day_ahead_slot(day).slot_at, version=version)


def started(facts: PlantMethodFacts, first: date, last: date) -> RetrospectiveRequest:
    actor = User.objects.filter(is_superuser=True).first()
    assert actor is not None
    return start_retrospective(
        actor,
        facts.plant.region_id,
        first,
        last,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )


def settle(request: RetrospectiveRequest, refused: dict[date, str]) -> None:
    for unit in request.units.all():
        unit.status, unit.finished_at = "done", NOW
        unit.reason = refused.get(unit.target_date, "")
        unit.outcome = "not_computed" if unit.reason else "computed"
        unit.save()
    RetrospectiveRequest.objects.filter(pk=request.pk).update(status="finished", finished_at=NOW)


def second_plant(system: System, monkeypatch: pytest.MonkeyPatch) -> PlantMethodFacts:
    plant = sibling_plant(system)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(hours=1), with_feed=False)
    weather_feed(plant, entry_complete_at=NOW, recent_entry_complete_at=NOW)
    keep_point_history_gaps(plant.region.latitude, plant.region.longitude, NOW)
    return facts


def text_of(client: Client, url: str, language: str = "en") -> str:
    """What the renewal panel says."""
    response = client.get(url, HTTP_ACCEPT_LANGUAGE=language)
    assert response.status_code == 200
    html = response.content.decode()
    if 'id="past-forecasts"' not in html:
        return ""
    section = html.split('id="past-forecasts"', 1)[1].split("</section>", 1)[0].split(">", 1)[1]
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", section)).split())


def operations(client: Client, language: str = "en") -> str:
    return text_of(client, reverse(OPERATIONS), language)


def plant_page(client: Client, plant: Plant, language: str = "en") -> str:
    url = reverse("admin:workspace_retrospective", args=(plant.region_id,))
    return text_of(client, url, language)


def renew_all(client: Client) -> None:
    response = client.post(reverse("admin:workspace_renew_all"))
    assert response.status_code == 302
    assert response["Location"] == f"{reverse(OPERATIONS)}#past-forecasts"


def test_nothing_to_renew_is_said_and_offers_no_button(site: Site, client: Client) -> None:
    stored(site[2], FIRST, version=VERSION)
    assert "No plant has a forecast of an earlier method." in operations(client)
    assert "Hiçbir santralde eski yöntemden tahmin yok." in operations(client, "tr")
    assert reverse("admin:workspace_renew_all") not in client.get(reverse(OPERATIONS)).text
    assert "past-forecasts" not in client.get(reverse("admin:index")).text
    renew_all(client)
    assert not RetrospectiveRequest.objects.exists()


def test_the_press_starts_every_plant_once(
    site: Site, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, facts = site
    other = second_plant(system, monkeypatch)
    stored(facts, DAYS[0], DAYS[2])
    stored(other, DAYS[1], DAYS[4])
    turkish = operations(client, "tr")
    assert "2 santralde 4 günün tahmini eski yöntemle yap\u0131lm\u0131ş." in turkish
    assert "eski tahminler kal\u0131c\u0131 olarak silinir." in turkish
    assert "Ekranlar dolu kal\u0131r, e-posta gitmez." in turkish
    assert "sabah 08:30 ile 10:00 aras\u0131nda ara verir." in turkish
    assert "Tüm santrallerin tahminlerini yenile" in turkish
    english = operations(client)
    assert "4 days at 2 plants were forecast by an earlier method." in english
    assert "It takes about 2 minutes, with a pause between 08:30 and 10:00" in english
    overview = client.get(reverse("admin:index")).text
    assert f'href="{reverse(OPERATIONS)}#past-forecasts"' in overview
    assert "4 days were forecast by an earlier method." in overview

    for _ in range(2):
        renew_all(client)
    assert list(
        RetrospectiveRequest.objects.order_by("plant_id").values_list(
            "plant_id", "first_day", "last_day", "status", "origin"
        )
    ) == [
        (plant.pk, DAYS[0], DAYS[2], "open", "manual"),
        (other.plant_id, DAYS[1], DAYS[4], "open", "manual"),
    ]
    assert "Renew the forecasts of all plants" not in operations(client)


def test_two_presses_at_once_start_one_calculation(site: Site) -> None:
    stored(site[2], DAYS[0], DAYS[2])
    clients = [verified_admin()[0], verified_admin()[0]]
    together = Barrier(2)

    def press(client: Client) -> None:
        try:
            together.wait(timeout=10)
            renew_all(client)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(press, clients))
    assert RetrospectiveRequest.objects.count() == 1


@pytest.mark.parametrize("calculating", [True, False])
def test_a_running_renewal_shows_each_plant_and_the_time_left(
    site: Site, client: Client, monkeypatch: pytest.MonkeyPatch, calculating: bool
) -> None:
    system, plant, facts = site
    other = second_plant(system, monkeypatch)
    request = started(facts, FIRST, FIRST + 19 * STEP)
    started(other, *DAYS[:2])
    units = list(request.units.order_by("-target_date"))
    for index, unit in enumerate(units[:12]):
        unit.status, unit.outcome = "done", "computed"
        unit.finished_at = NOW - timedelta(minutes=12 - index)
        unit.save()
    if calculating:
        request.units.filter(pk=units[12].pk).update(
            status="running", lease_token=uuid4(), lease_expires_at=NOW + timedelta(minutes=2)
        )
    page = operations(client)
    assert "Renewing: 12 of 22 days done." in page
    assert ("About 10 minutes left." in page) == calculating
    assert "It pauses between 08:30 and 10:00 in the morning." in page
    assert f"{plant.name} · 12 / 20" in page
    assert "Second plant · Queued" in page
    turkish = operations(client, "tr")
    assert "Yenileniyor: 22 günden 12 tanesi tamam." in turkish
    assert "Sabah 08:30 ile 10:00 aras\u0131nda kendiliğinden ara verir." in turkish
    assert plant_page(client, plant) == ""


def test_days_that_failed_are_offered_again(site: Site, client: Client) -> None:
    _, plant, facts = site
    refused = {DAYS[0]: "method_error", DAYS[1]: "method_error", DAYS[3]: "attempts_exhausted"}
    settle(started(facts, DAYS[0], DAYS[4]), refused)
    stored(facts, *refused)
    page = operations(client)
    assert "2 days were calculated by the present method." in page
    assert (
        "3 days could not be renewed and keep their earlier forecast: "
        "Calculation error (2), Failed after 3 tries (1)." in page
    )
    assert "Try the remaining 3 days again" in page
    assert "forecast by an earlier method" not in page
    assert f"{plant.name} · Calculation error 10 Nov 2026 \u2013 11 Nov 2026" in page
    assert "Kalan 3 günü yeniden dene" in operations(client, "tr")
    one = plant_page(client, plant, "tr")
    assert "3 gün yenilenemedi, eski hâliyle duruyor" in one
    assert plant.name not in one
    renew_all(client)
    assert RetrospectiveRequest.objects.count() == 2


def test_a_finished_renewal_names_the_days_that_are_empty(site: Site, client: Client) -> None:
    _, _, facts = site
    refused = dict.fromkeys((DAYS[0], DAYS[1], DAYS[3]), "short_meter_history")
    settle(started(facts, DAYS[0], DAYS[4]), {**refused, DAYS[4]: "superseded_inputs"})
    stored(facts, DAYS[3], version=VERSION)
    page = operations(client)
    assert "No forecast of an earlier method is left." in page
    assert "1 day was calculated by the present method." in page
    assert "2 days are empty: Production history too short (2)." in page
    assert "10 Nov 2026 \u2013 11 Nov 2026" in page
    assert "Eski yöntemden tahmin kalmad\u0131." in operations(client, "tr")


def test_days_out_of_reach_are_named_and_only_lose_their_old_forecast(
    site: Site, client: Client
) -> None:
    facts = site[2]
    too_early = [date(2025, 11, 5), date(2026, 4, 1)]
    stored(facts, *too_early)
    page = operations(client)
    assert "2 days cannot be calculated; their old forecasts are deleted for good" in page
    assert "Production history too short (1)" in page
    assert "Too little weather data (1)" in page
    assert "The screens stay filled" not in page
    assert "Renew the forecasts of all plants" in page
    stored(facts, DAYS[0])
    assert "1 day at 1 plant was forecast by an earlier method." in operations(client)
    MethodIssue.objects.filter(target_date=DAYS[0]).delete()
    renew_all(client)
    request = RetrospectiveRequest.objects.get()
    assert (request.first_day, request.last_day) == (too_early[0], too_early[1])

    settle(request, dict.fromkeys(too_early, "method_error"))
    RetrospectiveUnit.objects.exclude(target_date__in=too_early).delete()
    page = operations(client)
    assert "2 days cannot be calculated; their old forecasts are deleted for good" in page
    assert "keep their earlier forecast" not in page
    MethodIssue.objects.all().delete()
    assert "days have no forecast" in plant_page(client, facts.plant)
    assert str((NOW.date() - date(2026, 4, 4)).days) in plant_page(client, facts.plant)


def test_a_calculation_by_an_earlier_method_is_not_taken_for_a_renewal(
    site: Site, client: Client
) -> None:
    facts = site[2]
    settle(started(facts, DAYS[0], DAYS[4]), {DAYS[4]: "method_error"})
    stored(facts, *DAYS)
    page = operations(client)
    assert "5 days at 1 plant were forecast by an earlier method." in page
    assert "calculated by the present method" not in page
    assert "keep" not in page
    assert "Renew the forecasts of all plants" in page


def test_a_day_that_is_left_after_a_refusal_of_its_data_is_renewed(
    site: Site, client: Client
) -> None:
    facts = site[2]
    settle(started(facts, DAYS[0], DAYS[1]), {DAYS[0]: "delivery_protected"})
    stored(facts, DAYS[0])
    page = operations(client)
    assert "1 day at 1 plant was forecast by an earlier method." in page
    assert "1 day was calculated by the present method." in page
    assert "keeps its earlier forecast" not in page
    assert "empty" not in page


def test_a_failed_live_day_of_an_earlier_method_is_listed_once(site: Site, client: Client) -> None:
    facts = site[2]
    settle(started(facts, DAYS[0], DAYS[0]), {DAYS[0]: "method_error"})
    held_issue(
        facts, day=DAYS[0], origin=MethodIssueOrigin.LIVE, version=OLD, status="missing_hours"
    )
    page = operations(client)
    assert "1 day could not be renewed and keeps its earlier forecast" in page
    assert "empty" not in page


def test_only_plants_with_days_not_tried_yet_are_counted(
    site: Site, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, _, facts = site
    settle(started(facts, DAYS[0], DAYS[0]), {DAYS[0]: "method_error"})
    stored(facts, DAYS[0])
    stored(second_plant(system, monkeypatch), DAYS[1], DAYS[2])
    page = operations(client)
    assert "2 days at 1 plant were forecast by an earlier method." in page
    assert "Renew the forecasts of all plants" in page


def test_a_renewal_that_left_only_empty_days_says_so(site: Site, client: Client) -> None:
    _, plant, facts = site
    settle(started(facts, DAYS[0], DAYS[0]), {DAYS[0]: "short_meter_history"})
    page = operations(client)
    assert "No forecast of an earlier method is left." in page
    assert "No plant has a forecast" not in page
    assert "1 day is empty: Production history too short (1)." in page
    stored(facts, DAYS[0], version=VERSION)
    assert "240 days have no forecast." in plant_page(client, plant)


@pytest.mark.parametrize(
    ("case", "reason", "turkish"),
    [
        (
            "no_weather",
            "No stored weather data for this location",
            "Bu konum için kay\u0131tl\u0131 hava verisi yok",
        ),
        (
            "arriving",
            "Weather data for this location is still arriving",
            "Bu konumun hava verisi henüz geliyor",
        ),
        (
            "suspended",
            "The plant cannot be calculated at present",
            "Santral şu anda hesaplanam\u0131yor",
        ),
    ],
)
def test_a_plant_that_cannot_be_calculated_yet_keeps_its_forecasts(
    monkeypatch: pytest.MonkeyPatch, case: str, reason: str, turkish: str
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    client, _ = verified_admin()
    if case == "arriving":
        weather_feed(plant)
    elif case == "suspended":
        Region.objects.filter(pk=system.region.pk).update(status="suspended")
    else:
        missing = plant_page(client, plant, "tr")
        assert "241 günün tahmini yok. Henüz hesaplanam\u0131yor: Bu konum" in missing
        assert "Eksik günleri hesapla" not in missing
        client.post(reverse("admin:workspace_renew_plant", args=(plant.region_id,)))
        assert not RetrospectiveRequest.objects.exists()
    stored(facts, DAYS[0], DAYS[1])
    for page in (operations(client), plant_page(client, plant)):
        assert f"2 days cannot be renewed yet: {reason} (2)." in page
        assert "Renew the forecasts of all plants" not in page
    assert f"2 gün henüz yenilenemiyor: {turkish} (2)." in operations(client, "tr")
    renew_all(client)
    assert not RetrospectiveRequest.objects.exists()


def test_a_plant_with_hosted_history_still_waits_for_the_weather_centres(
    monkeypatch: pytest.MonkeyPatch, client: Client
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    weather_feed(plant, entry_complete_at=NOW, recent_entry_complete_at=NOW)
    stored(facts, DAYS[0])
    assert "Weather data for this location is still arriving" in plant_page(client, plant)
    assert "Weather data for this location is still arriving" in operations(client)

    keep_point_history_gaps(plant.region.latitude, plant.region.longitude, NOW)
    assert "Weather data for this location is still arriving" not in plant_page(client, plant)
    assert "Renew the forecasts of all plants" in operations(client)


def test_a_plant_with_another_calculation_waits_for_it(site: Site, client: Client) -> None:
    _, plant, facts = site
    stored(facts, DAYS[0])
    started(facts, DAYS[2], DAYS[3])
    RetrospectiveRequest.objects.update(origin="automatic", actor=None)
    page = operations(client)
    assert f"Another calculation is running for {plant.name}." in page
    assert "Renew the forecasts of all plants" not in page
    renew_all(client)
    assert RetrospectiveRequest.objects.count() == 1


@pytest.mark.parametrize(
    ("waits_for", "said"),
    [
        ("review", "2 days cannot be renewed yet: The plant cannot be calculated at present (2)."),
        ("calculation", "Another calculation is running for"),
    ],
)
def test_failed_days_of_a_plant_that_waits_are_named_once(
    site: Site, client: Client, waits_for: str, said: str
) -> None:
    system, _, facts = site
    settle(started(facts, *DAYS[:2]), dict.fromkeys(DAYS[:2], "method_error"))
    stored(facts, *DAYS[:2])
    if waits_for == "review":
        Region.objects.filter(pk=system.region.pk).update(status="suspended")
    else:
        other = started(facts, *DAYS[2:4])
        RetrospectiveRequest.objects.filter(pk=other.pk).update(origin="automatic", actor=None)
    page = operations(client)
    assert said in page
    assert "keep their earlier forecast" not in page
    assert page.count("10 Nov 2026") == (1 if waits_for == "review" else 0)


def test_one_plant_is_renewed_from_its_own_page(site: Site, client: Client) -> None:
    _, plant, facts = site
    stored(facts, DAYS[0], DAYS[2])
    url = reverse("admin:workspace_retrospective", args=(plant.region_id,))
    page = plant_page(client, plant, "tr")
    assert "Bu santralin tahminlerini yenile" in page
    assert "2 günün tahmini eski yöntemle yap\u0131lm\u0131ş." in page
    assert "tahmini yok" not in page
    response = client.post(reverse("admin:workspace_renew_plant", args=(plant.region_id,)))
    assert response["Location"] == url
    request = RetrospectiveRequest.objects.get()
    assert (request.first_day, request.last_day) == (DAYS[0], DAYS[2])
    assert plant_page(client, plant) == ""
    assert 'data-state="open"' in client.get(url).text


def test_missing_days_are_calculated_from_the_plants_page(
    site: Site, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant, facts = site
    settle(started(facts, DAYS[0], DAYS[1]), dict.fromkeys(DAYS[:2], "missing_hours"))
    stored(facts, DAYS[2], version=VERSION)
    page = plant_page(client, plant, "tr")
    assert "238 günün tahmini yok." in page
    assert "Eksik günleri hesapla" in page
    assert "eski yöntemden" not in page
    assert "238" not in operations(client)
    monkeypatch.setattr(forecast_renewal, "MAX_UNITS", 100)
    client.post(reverse("admin:workspace_renew_plant", args=(plant.region_id,)))
    request = RetrospectiveRequest.objects.latest("pk")
    assert (request.first_day, request.last_day) == (date(2026, 8, 23), date(2026, 11, 30))


def test_days_that_a_new_try_can_fill_stay_missing(
    site: Site, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, facts = site
    refused = {
        DAYS[0]: "method_error",
        DAYS[1]: "attempts_exhausted",
        DAYS[2]: "short_meter_history",
        DAYS[3]: "missing_hours",
    }
    settle(started(facts, DAYS[0], DAYS[3]), refused)
    assert "239 days have no forecast." in plant_page(client, plant)
    held_issue(facts, day=DAYS[4], origin=MethodIssueOrigin.LIVE, status="missing_hours")
    assert "239 days have no forecast." in plant_page(client, plant)
    configuration = plant.current_configuration
    assert configuration is not None
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=NOW - timedelta(days=60),
        ends_at=NOW - timedelta(days=60) + timedelta(hours=1),
        energy_mwh=1,
        source="meter",
        recorded_by=system.member,
    )
    assert "240 days have no forecast." in plant_page(client, plant)


@pytest.mark.parametrize("chosen", [False, True])
def test_the_dates_are_folded_until_somebody_chose_some(
    site: Site, client: Client, chosen: bool
) -> None:
    url = reverse("admin:workspace_retrospective", args=(site[1].region_id,))
    page = client.get(url, {"first_day": str(FIRST)} if chosen else {}).text
    assert ('<details class="disclosure" open>' in page) == chosen
    assert "<summary>Only certain days</summary>" in page


def _busy() -> DatabaseError:
    error = DatabaseError()
    error.__cause__ = LockNotAvailable()
    return error


@pytest.mark.parametrize("failure", [lambda: ConflictError(ErrorCode.CONFLICT), _busy])
def test_a_plant_that_changes_during_the_press_is_reported(
    site: Site,
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    failure: Callable[[], Exception],
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise failure()

    stored(site[2], DAYS[0])
    monkeypatch.setattr(forecast_renewal, "start_retrospective", refuse)
    renew_all(client)
    page = client.get(reverse(OPERATIONS)).text
    assert "1 plant was being changed and was not started." in page


def test_a_fault_of_the_database_is_not_taken_for_a_busy_plant(
    site: Site, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise DatabaseError("broken")

    stored(site[2], DAYS[0])
    monkeypatch.setattr(forecast_renewal, "start_retrospective", fail)
    with pytest.raises(DatabaseError, match="broken"):
        renew_all(client)


def test_a_place_without_a_plant_has_nothing_to_renew(client: Client) -> None:
    system = make_system()
    url = reverse("admin:workspace_renew_plant", args=(system.region.pk,))
    assert client.post(url).status_code == 302
    assert not RetrospectiveRequest.objects.exists()


def test_a_deleted_plant_is_neither_counted_nor_renewed(site: Site, client: Client) -> None:
    system, plant, facts = site
    stored(facts, DAYS[0])
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    assert "No plant has a forecast of an earlier method." in operations(client)
    url = reverse("admin:workspace_renew_plant", args=(plant.region_id,))
    assert client.post(url).status_code == 404


@pytest.mark.parametrize("name", ["workspace_renew_all", "workspace_renew_plant"])
def test_the_press_needs_an_administrator_with_a_current_proof(site: Site, name: str) -> None:
    _, plant, facts = site
    stored(facts, DAYS[0])
    url = reverse(f"admin:{name}", args=(plant.region_id,) if name.endswith("plant") else ())
    assert expired_admin()[0].post(url).status_code == 403
    member = Client()
    member.force_login(User.objects.create_user("reader"))
    assert member.post(url).status_code == 302
    assert verified_admin()[0].get(url).status_code == 405
    assert not RetrospectiveRequest.objects.exists()


def test_the_span_of_a_press_stays_within_one_request(
    site: Site, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored(site[2], DAYS[0], DAYS[4])
    monkeypatch.setattr(forecast_renewal, "MAX_UNITS", 3)
    monkeypatch.setattr(retrospective_reads, "MAX_UNITS", 3)
    renew_all(client)
    request = RetrospectiveRequest.objects.get()
    assert (request.first_day, request.last_day) == (DAYS[2], DAYS[4])


def test_missing_centre_history_releases_a_point_after_two_days(
    monkeypatch: pytest.MonkeyPatch, client: Client
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    complete = NOW - timedelta(days=2)
    weather_feed(plant, entry_complete_at=complete, recent_entry_complete_at=complete)
    stored(facts, DAYS[0])
    assert "Weather data for this location is still arriving" not in plant_page(client, plant)
    assert "Renew the forecasts of all plants" in operations(client)
