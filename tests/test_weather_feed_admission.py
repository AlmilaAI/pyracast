import re
from datetime import UTC, date, datetime
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx
import pytest
from django.contrib.admin.models import LogEntry
from django.core.management import call_command
from django.core.signing import Signer
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.hosted_weather.models import WeatherHistorySettings, WeatherService
from pyracast.hosted_weather.plan import history_plan, run_published_at
from pyracast.method_forecasts.background_admission import Resource
from pyracast.method_forecasts.background_candidates import ranked_background_candidates
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import Row, Values, record_capacity
from pyracast.plants.models import (
    CapacityOrigin,
    MethodIssueOrigin,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ObservationInput
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.api import verified_admin
from tests.support.concurrency import paused_in
from tests.support.delivery_health import alarm_count, health_count
from tests.support.domain import System, make_system
from tests.support.method_issues import TRACKING_ARRAYS
from tests.support.production_files import import_file
from tests.support.retrospective import held_issue
from tests.support.weather_accounts import proof, refused, seed_services
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    DECLARED_START,
    HOUR,
    SECOND,
    TODAY,
    WEATHER_ACTOR,
    ZONE,
    WeatherKey,
    WeatherScenario,
    complete_horizon,
    midnight,
    request_key,
    seed_held,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)

NOON = datetime(2026, 12, 14, 12, tzinfo=UTC)


def _start(weather: WeatherScenario) -> None:
    weather.reconcile()
    queued = weather.publish()
    assert [message.actor_name for message in queued] == [WEATHER_ACTOR]
    weather.deliver(queued[0].args[0])
    keys = [request_key(request) for _, request in weather.requests]
    assert len(keys) == 20
    assert [key.first_hour for key in keys[:4]] == [midnight(TODAY)] * 4


def test_qualifying_approval_starts_weather_collection_without_meter_data(
    weather: WeatherScenario,
) -> None:
    weather.plant()
    _start(weather)


def _register(system: System) -> Plant:
    return create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="South", production_start=DECLARED_START),
        Values(100, 130, DECLARED_START, mounting_type="tracking"),
    )


def _empty_approved() -> System:
    system = make_system(approved=True)
    return system


def test_empty_approved_location_starts_weather_after_qualifying_plant_registration(
    weather: WeatherScenario,
) -> None:
    system = _empty_approved()
    weather.reconcile()
    assert weather.publish() == []
    assert not weather.requests
    _register(system)
    _start(weather)


def test_approved_refused_layout_starts_weather_once_corrected_in_place(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant(mounting="fixed")
    weather.reconcile()
    assert weather.publish() == []
    assert not weather.requests
    record_capacity(
        plant,
        (Row(1, DECLARED_START, 100, 130, arrays=TRACKING_ARRAYS),),
        actor=weather.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=AS_OF,
        revision=2,
    )
    _start(weather)


def test_history_plan_clips_fixed_window_to_until() -> None:
    items = history_plan(date(2026, 1, 1), ZONE, datetime(2026, 1, 15, 12, tzinfo=UTC))
    assert max(item.window.start.date() for item in items if item.kind == "fixed_24h") == date(
        2026, 1, 15
    )


def _metered(weather: WeatherScenario, name: str = "North", longitude: float = 35) -> Plant:
    plant = weather.plant(name, longitude=longitude)
    weather.connect(plant)
    return plant


def _location(plant: Plant) -> tuple[Member, int, int]:
    tenant = plant.region.tenant_id
    return Member(Membership.objects.get(tenant_id=tenant).user), tenant, plant.region_id


def _purge(weather: WeatherScenario, plant: Plant) -> None:
    trash_region(*_location(plant))
    weather.clock.advance(RETENTION + SECOND)
    for _ in range(5):
        purge_expired(weather.clock.now)
        if not Region.objects.exists():
            break
    assert Plant.objects.count() == Region.objects.count() == 0


def test_discovery_skips_a_plant_purged_after_selection(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts import weather_history_reconcile as planner

    plant = _register(_empty_approved())
    paused_in(
        weather.monkeypatch,
        planner,
        "_open",
        lambda: planner.reconcile_weather_feeds(AS_OF),
        lambda: _purge(weather, plant),
    )
    assert not weather.feeds(plant).exists()
    assert weather.publish() == []
    assert not weather.requests


def test_weather_collection_continues_across_suspension_trash_restore_and_purge(
    weather: WeatherScenario,
) -> None:
    plant = _metered(weather)
    _start(weather)
    decide_review(weather.admin, plant.region_id, "suspend", reason="Pause")
    trash_region(*_location(plant))
    restore_region(*_location(plant))
    _purge(weather, plant)
    weather.clock.advance(4 * HOUR)
    weather.reconcile()
    queued = weather.publish()
    assert [message.actor_name for message in queued] == [WEATHER_ACTOR]
    weather.deliver(queued[0].args[0])
    assert request_key(weather.requests[20][1]).first_hour == midnight(weather.clock.now.date())


def _import_requests(weather: WeatherScenario, ages: tuple[int, ...]) -> list[WeatherKey]:
    call_command("flush", interactive=False, verbosity=0)
    seed_services()
    WeatherService.objects.get(mode="paid")
    WeatherHistorySettings.objects.get_or_create()
    weather.clock.now = AS_OF
    weather.requests.clear()
    system = _empty_approved()
    plant = _register(system)
    if ages:
        starts = [midnight(TODAY - age * DAY) + 9 * HOUR for age in ages]
        import_file(
            system, plant, [ObservationInput(at, at + HOUR, Decimal(20), "valid") for at in starts]
        )
        assert set(
            ProductionObservation.objects.filter(plant=plant).values_list("starts_at", flat=True)
        ) == set(starts)
    weather.reconcile()
    for message in weather.publish():
        assert message.actor_name == WEATHER_ACTOR
        weather.deliver(message.args[0])
    return [request_key(request) for _, request in weather.requests]


def test_production_import_does_not_change_weather_plan_or_requests(
    weather: WeatherScenario,
) -> None:
    empty, recent, extended = (_import_requests(weather, ages) for ages in ((), (10,), (400, 10)))
    assert empty == recent == extended
    assert len(empty) == 20


class _Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[tuple[str, dict[str, str], list[str]]] = []
        self.inside = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "form":
            self.forms.append((fields.get("action") or "", {}, []))
            self.inside = True
        if self.inside and tag in {"button", "input"} and (name := fields.get("name")):
            _, values, visible = self.forms[-1]
            values[name] = fields.get("value") or ""
            if fields.get("type") == "number":
                visible.append(name)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.inside = False


def _form(client: Client, url: str, action: str) -> tuple[str, dict[str, str], list[str]]:
    page = client.get(url)
    assert page.status_code == 200
    parser = _Forms()
    parser.feed(page.content.decode())
    (selection,) = [row for row in parser.forms if row[1].get("action", "").startswith(action)]
    target, values, visible = selection
    return urljoin(url, target), values, visible


def _retry_form(client: Client) -> tuple[str, dict[str, str]]:
    page = client.get("/admin/")
    link = next(
        check.action_url
        for check in page.context["health_summary"].checks
        if check.key == "weather_history_stopped"
    )
    assert f'href="{link}"' in page.content.decode()
    details = client.get(link).content.decode()
    plant_link = re.search(r'href="(/admin/plants/\d+/#weather-history)"', details)
    url, values, _ = _form(
        client, plant_link[1] if plant_link else link, "resolve_weather_incident"
    )
    return url, values | proof(auth=True)


def _refuse(weather: WeatherScenario) -> None:
    before = len(weather.requests)
    weather.answer = lambda _: httpx.Response(401)
    weather.reconcile()
    (message,) = weather.publish()
    assert message.actor_name == WEATHER_ACTOR
    weather.deliver(message.args[0])
    assert len(weather.requests) == before + 1
    assert refused()


def _clear_refusal(client: Client) -> None:
    before = LogEntry.objects.count()
    url, values = _retry_form(client)
    assert client.post(url, values).status_code == 302
    assert not refused()
    assert LogEntry.objects.count() == before + 1


def test_delivery_health_and_console_retry_work_at_zero_plants(weather: WeatherScenario) -> None:
    plant = _metered(weather)
    _refuse(weather)
    _purge(weather, plant)
    assert alarm_count("weather_history_stopped", weather.clock.now) >= 1
    _clear_refusal(verified_admin()[0])


@pytest.mark.usefixtures("paid_road_only")
def test_stale_access_refusal_retry_cannot_clear_a_later_refusal(weather: WeatherScenario) -> None:
    _metered(weather)
    _refuse(weather)
    url, values = _retry_form(weather.client)
    _clear_refusal(verified_admin()[0])
    _refuse(weather)
    before = LogEntry.objects.count()
    weather.client.post(url, values)
    assert refused()
    assert LogEntry.objects.count() == before
    assert weather.publish() == []


def quoted_calls(page: str) -> int:
    token = re.search(r'name="weather_preview_token" value="([^"]+)"', page)
    assert token
    preview = Signer(salt="weather-extension-preview").unsign_object(token[1])
    return int(preview["entry"])


def test_approval_estimate_quotes_marginal_point_calls_without_meter_data(
    weather: WeatherScenario,
) -> None:
    weather.clock.now = NOON
    weather.client, weather.admin = verified_admin()
    pending = weather.plant(approved=False)
    cold = weather.page(pending)
    weather.plant("Second workspace")
    warm = weather.page(pending)
    assert quoted_calls(cold) == 1992
    assert quoted_calls(warm) == 0
    assert not weather.requests


def test_background_weather_ranking_ignores_private_plant_live_issue_state(
    weather: WeatherScenario,
) -> None:
    a = _metered(weather)
    facts = PlantMethodFacts.objects.create(
        plant=a,
        revision=1,
        latitude=39,
        longitude=35,
        altitude_m=1000,
        recorded_at=AS_OF,
        history_from=TODAY - 100 * DAY,
        actor=weather.admin,
        reason="Site survey",
    )
    held_issue(
        facts,
        day=TODAY + DAY,
        slot=AS_OF.replace(hour=5, minute=40, second=0),
        issued_at=AS_OF,
        origin=MethodIssueOrigin.LIVE,
    )
    weather.reconcile()
    _metered(weather, "East", 36)
    weather.reconcile()
    candidate = next(ranked_background_candidates(weather.clock.now, Resource.WEATHER))
    assert candidate.tier == 0
    weather.slice(candidate.job_id)
    assert float(weather.requests[0][1].url.params["longitude"]) == a.region.longitude


def _entry_limit(client: Client, limit: int) -> None:
    url, values, visible = _form(client, "/admin/settings/", "save_weather_history")
    values[visible[0]] = str(limit)
    assert client.post(url, values).status_code == 302


def test_purged_plant_does_not_reset_point_entry_spend_for_new_plant_at_same_point(
    weather: WeatherScenario,
) -> None:
    _entry_limit(weather.client, 20)
    first = _metered(weather)
    _start(weather)
    _purge(weather, first)
    weather.clock.advance(4 * HOUR)
    weather.client, weather.admin = verified_admin()
    second = _metered(weather, "New plant")
    after = weather.clock.now
    # A cold month of forward runs would exhaust a fresh allowance before reaching entry.
    forward = complete_horizon(TODAY, after.date()) - complete_horizon(TODAY)
    seed_held(second, forward, fetched_at=after)
    weather.requests.clear()
    for _ in range(12):
        weather.reconcile()
        messages = weather.publish()
        if not messages:
            break
        assert len(messages) == 1
        assert messages[0].actor_name == WEATHER_ACTOR
        weather.deliver(messages[0].args[0])
    keys = [request_key(request) for _, request in weather.requests]
    assert [
        key
        for key in keys
        if key.kind != "single_run" or run_published_at(key.model, key.first_hour) <= AS_OF
    ] == []
    assert health_count("weather_history_load_limit", weather.clock.now) == 1
    _entry_limit(verified_admin()[0], 40)
    weather.reconcile()
    assert [m.actor_name for m in weather.publish()] == [WEATHER_ACTOR]
