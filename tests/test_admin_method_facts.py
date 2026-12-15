from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from importlib import import_module

import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import Client, override_settings
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member, Platform
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.forecasts.validation import validate_binding
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import (
    DeclareLayout,
    OtherGenerationSpec,
    StorageSpec,
    Values,
    assumed_array_for_mounting,
)
from pyracast.plants.models import MountingType, Plant, PlantMethodFacts
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.regions.operations import approve_location_change, request_location_change
from tests.support.admin_setup import form_fields, plant_without_declaration
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import FakeAdapter, System, make_system, provider_key
from tests.support.hosted_weather import seed_hosted_run

pytestmark = pytest.mark.django_db(transaction=True)

NOW = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)
START = date(2025, 10, 23)
HISTORY = date(2025, 12, 4)
ACTION = "save_forecast_details"
ALTITUDE_ERROR = b"Enter the altitude in metres."
STALE = b"This plant changed after you opened this page."


@pytest.fixture(autouse=True)
def plant_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def approved_plant(
    *, mounting_type: str = "tracking", first_day: date = START, label: str = ""
) -> tuple[System, Plant]:
    system = make_system(approved=True, label=label)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=first_day, name="Approved plant"),
        Values(80, 100, first_day, mounting_type=mounting_type),
    )
    return system, plant


def facts(plant: Plant, actor: User, revision: int = 1) -> PlantMethodFacts:
    return PlantMethodFacts.objects.create(
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        plant=plant,
        revision=revision,
        altitude_m=812,
        history_from=HISTORY,
        recorded_at=NOW - timedelta(days=1),
        actor=actor,
        reason="Use the site's recorded history",
    )


def move(system: System, *, reapprove: bool = True) -> None:
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=39.9334,
        longitude=32.8597,
    )
    approve_location_change(system.admin, change.pk, expected_revision=system.region.revision)
    if reapprove:
        approve_region(system.admin, system.region.pk, None, NOW, verified_market_code=False)
    system.region.refresh_from_db()


def hosted_altitude(elevation: float, fetched_at: datetime, mode: str) -> None:
    day_start = NOW.replace(hour=0, minute=0)
    seed_hosted_run(
        model="icon_global",
        kind="fixed_24h",
        first_hour=day_start,
        hour_count=24,
        latitude=coordinate_decimal(39.93),
        longitude=coordinate_decimal(32.86),
        mode=mode,
        cell_latitude=39.93,
        cell_longitude=32.86,
        elevation_m=elevation,
        ghi=[100] * 24,
        dni=[100] * 24,
        dhi=[100] * 24,
        temperature_2m=[20] * 24,
        wind_speed_10m=[3] * 24,
        request={},
        fetched_at=fetched_at,
        sha256="a" * 64,
    )


def shown_fields(client: Client, path: str) -> dict[str, str]:
    page = client.get(path)
    assert page.status_code == 200, page.content
    return form_fields(page.content, ACTION)


def save_values(**changes: str) -> dict[str, str]:
    return {
        "action": ACTION,
        "facts-altitude_m": "812,5",
        "facts-history_from": HISTORY.isoformat(),
        "facts-reason": "Check the recorded details",
        **changes,
    }


def test_forecast_details_show_the_existing_altitude_and_save_a_located_revision() -> None:
    system, plant = approved_plant()
    original = facts(plant, system.admin)
    client, actor = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    page = client.get(path)

    assert b"Edit forecast details" in page.content
    form = page.context["facts_form"]
    assert (float(form["altitude_m"].value()), str(form["history_from"].value())) == (
        812,
        HISTORY.isoformat(),
    )
    saved = client.post(path, form_fields(page.content, ACTION) | save_values(), follow=True)
    assert b"Forecast details saved." in saved.content
    latest = PlantMethodFacts.objects.get(plant=plant, revision=2)
    assert (latest.altitude_m, latest.history_from, latest.actor_id) == (812.5, HISTORY, actor.pk)
    point = PlantMethodFacts.objects.values_list("latitude", "longitude").get(pk=latest.pk)
    assert point == (system.region.latitude, system.region.longitude)
    original.refresh_from_db()
    assert (original.altitude_m, original.history_from) == (812, HISTORY)


@pytest.mark.parametrize("weather_held", [True, False])
@override_settings(PYRACAST_OPENMETEO_API_KEY=provider_key("WEATHER"))
def test_the_altitude_proposal_follows_the_approved_cell(weather_held: bool) -> None:
    system, plant = approved_plant()
    facts(plant, system.admin)
    move(system)
    if weather_held:
        hosted_altitude(680, NOW, "paid")
        hosted_altitude(640, NOW - timedelta(hours=1), "free")
    client, _ = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    page = client.get(path)

    assert b"Edit forecast details" in page.content
    form = page.context["facts_form"]
    altitude = form["altitude_m"].value()
    assert (None if altitude is None else float(altitude)) == (680 if weather_held else None)
    if weather_held:
        with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
            free = client.get(path)
        assert float(free.context["facts_form"]["altitude_m"].value()) == 640
    assert str(form["history_from"].value()) == HISTORY.isoformat()
    if not weather_held:
        refused = client.post(
            path, form_fields(page.content, ACTION) | save_values(**{"facts-altitude_m": ""})
        )
        assert refused.status_code == 400, refused.content
        assert ALTITUDE_ERROR in refused.content
        assert PlantMethodFacts.objects.filter(plant=plant).count() == 1


@pytest.mark.parametrize(
    ("language", "altitude_text", "history_text"),
    [
        (
            "en",
            "Enter the altitude in metres.",
            "Choose 23 October 2025 or a later day, no later than today.",
        ),
        (
            "tr",
            "Rak\u0131m\u0131 metre olarak girin.",
            "23 Ekim 2025 veya sonraki, en geç bugün olan bir gün seçin.",
        ),
    ],
)
@pytest.mark.parametrize(
    ("field", "value"),
    [("altitude_m", "8e2"), ("history_from", "2025-10-22"), ("history_from", "2026-12-11")],
)
def test_forecast_details_refuse_an_invalid_field(
    field: str, value: str, language: str, altitude_text: str, history_text: str
) -> None:
    system, plant = approved_plant()
    facts(plant, system.admin)
    client, _ = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    refused = client.post(
        path,
        shown_fields(client, path) | save_values(**{f"facts-{field}": value}),
        HTTP_ACCEPT_LANGUAGE=language,
    )

    assert refused.status_code == 400, refused.content
    message = altitude_text if field == "altitude_m" else history_text
    assert message.encode() in refused.content
    assert f'href="#id_facts-{field}"'.encode() in refused.content
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 1


@pytest.mark.parametrize(
    ("language", "stale_text"),
    [
        ("en", STALE.decode()),
        ("tr", "Bu sayfay\u0131 a\u00e7t\u0131ktan sonra santral de\u011fi\u015fti."),
    ],
)
@pytest.mark.parametrize("location_changed", [True, False])
def test_forecast_details_from_an_older_page_cannot_overwrite_a_change(
    location_changed: bool, language: str, stale_text: str
) -> None:
    system, plant = approved_plant()
    facts(plant, system.admin, revision=2)
    client, _ = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    fields = shown_fields(client, path)
    if location_changed:
        move(system)
    else:
        facts(plant, system.admin, revision=3)

    refused = client.post(path, fields | save_values(), HTTP_ACCEPT_LANGUAGE=language)
    assert refused.status_code == 400, refused.content
    assert stale_text.encode() in refused.content
    assert b'value="812,5"' in refused.content
    assert PlantMethodFacts.objects.filter(plant=plant).count() == (1 if location_changed else 2)


def test_a_forecast_details_save_keeps_the_entered_values_when_a_move_awaits_approval() -> None:
    system, plant = approved_plant()
    facts(plant, system.admin, revision=2)
    client, _ = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    values = shown_fields(client, path) | save_values()
    move(system, reapprove=False)

    refused = client.post(path, values)

    assert refused.status_code == 400, refused.content
    assert STALE in refused.content
    assert b">812,5</dd>" in refused.content
    assert b"Edit forecast details" not in refused.content
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 1


@pytest.mark.parametrize(("mounting", "has_facts"), [("tracking", False), ("fixed", True)])
def test_forecast_details_cannot_be_edited_before_enrolment_or_for_fixed_panels(
    mounting: str, has_facts: bool
) -> None:
    system, plant = approved_plant(mounting_type=mounting)
    if has_facts:
        facts(plant, system.admin)
    client, _ = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"

    assert b"Edit forecast details" not in client.get(path).content
    refused = client.post(
        path,
        save_values(
            **{"facts-expected_revision": str(int(has_facts)), "facts-region_revision": "1"}
        ),
    )
    assert refused.status_code == 400, refused.content
    assert PlantMethodFacts.objects.filter(plant=plant).count() == int(has_facts)


@pytest.mark.parametrize(
    ("start", "expected"),
    [(date(2025, 1, 1), date(2025, 12, 10)), (date(2026, 6, 1), date(2026, 6, 1))],
)
def test_initial_history_starts_within_the_last_year_and_after_production(
    start: date, expected: date
) -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Tracker", production_start=start),
        Values(80, 100, start, mounting_type="tracking"),
    )
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )
    plant.refresh_from_db()
    operator = import_module("pyracast.method_forecasts.operator")

    assert (
        operator.proposed_facts(
            plant, NOW.date(), as_of=NOW, mode=operator.configured_facts_mode()
        ).history_from
        == expected
    )


def test_forecast_details_have_no_management_command() -> None:
    with pytest.raises(CommandError, match="Unknown command: 'set_method_facts'"):
        call_command("set_method_facts")


def test_a_forecast_details_save_waits_for_a_demotion_and_is_refused() -> None:
    _, plant = approved_plant()
    _, actor = verified_admin()
    original = facts(plant, actor)
    store_facts = import_module("pyracast.method_forecasts.operator").store_facts

    def demote() -> None:
        User.objects.filter(pk=actor.pk).update(is_superuser=False)

    def save() -> str | None:
        try:
            store_facts(
                actor,
                plant,
                640,
                HISTORY,
                "Update the recorded details",
                expected_revision=1,
                region_revision=plant.region.revision,
            )
        except ForbiddenError as error:
            return error.code
        return None

    _, refusal = behind_open_transaction(demote, save)

    assert refusal == ErrorCode.PLATFORM_ADMIN_REQUIRED
    assert list(PlantMethodFacts.objects.filter(plant=plant)) == [original]


def test_a_forecast_details_save_asks_for_reload_after_settings_switch_to_fixed_panels() -> None:
    system, plant = approved_plant()
    original = facts(plant, system.admin)
    client, _ = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    opened = shown_fields(client, path) | save_values()
    save_capacity(
        Platform(system.admin),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=80.0,
            inverter_capacity_mw=None,
            arrays=(assumed_array_for_mounting(MountingType.FIXED),),
            stations=(),
            storage=StorageSpec(),
            other_generation=OtherGenerationSpec(),
        ),
    )

    refused = client.post(path, opened)

    assert refused.status_code == 400, refused.content
    assert STALE in refused.content
    assert f'href="{path}">Reload plant</a>'.encode() in refused.content
    assert b'href="#id_facts-' not in refused.content
    assert b"Edit forecast details" not in refused.content
    assert b"812,5" not in refused.content
    assert list(PlantMethodFacts.objects.filter(plant=plant)) == [original]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_forecast_altitude_displays_as_a_plain_number_and_can_be_saved_again(language: str) -> None:
    system, plant = approved_plant()
    facts(plant, system.admin)
    client, _ = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    saved = client.post(
        path, shown_fields(client, path) | save_values(**{"facts-altitude_m": "0.00005"})
    )
    assert saved.status_code == 302, saved.content
    reopened = client.get(path, HTTP_ACCEPT_LANGUAGE=language)
    fields = form_fields(reopened.content, ACTION)
    form = reopened.context["facts_form"]
    altitude = form["altitude_m"].value()
    assert b"0.00005" in reopened.content
    assert reopened.content.count(b"0.00005") == 2
    date = HISTORY + timedelta(days=1)

    saved_again = client.post(
        path,
        fields
        | save_values(
            **{"facts-altitude_m": str(altitude), "facts-history_from": date.isoformat()}
        ),
    )

    assert saved_again.status_code == 302, saved_again.content
    latest = PlantMethodFacts.objects.get(plant=plant, revision=3)
    assert (latest.altitude_m, latest.history_from) == (0.00005, date)


def test_the_forecast_history_input_shows_the_plant_local_date_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = approved_plant()
    facts(plant, system.admin)
    client, _ = verified_admin()
    monkeypatch.setattr(timezone, "now", lambda: NOW.replace(hour=22))

    page = client.get(f"/admin/plants/{system.region.pk}/")

    date_input = page.context["facts_form"]["history_from"].as_widget()
    assert f'min="{START.isoformat()}"' in date_input
    assert 'max="2026-12-11"' in date_input


def test_forecast_details_are_refused_for_a_location_without_a_plant() -> None:
    system = make_system(approved=True)
    client, _ = verified_admin()

    refused = client.post(
        f"/admin/plants/{system.region.pk}/",
        save_values(**{"facts-expected_revision": "0", "facts-region_revision": "1"}),
    )

    assert refused.status_code == 400, refused.content
    assert not PlantMethodFacts.objects.exists()


def test_a_plant_without_a_declaration_has_no_proposed_forecast_details() -> None:
    system = make_system()
    plant = plant_without_declaration(system, system.region, "Damaged plant")
    operator = import_module("pyracast.method_forecasts.operator")

    with pytest.raises(DomainError) as refused:
        operator.proposed_facts(plant, NOW.date(), as_of=NOW, mode=operator.configured_facts_mode())

    assert refused.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE


def _seed_cell_run(latitude: float, longitude: float, elevation: float) -> HostedRun:
    lat, lon = coordinate_decimal(latitude), coordinate_decimal(longitude)
    return seed_hosted_run(
        model="icon_global",
        kind="fixed_24h",
        first_hour=NOW.replace(hour=0, minute=0),
        hour_count=24,
        latitude=lat,
        longitude=lon,
        mode="paid",
        cell_latitude=float(lat),
        cell_longitude=float(lon),
        elevation_m=elevation,
        ghi=[100] * 24,
        dni=[100] * 24,
        dhi=[100] * 24,
        temperature_2m=[20] * 24,
        wind_speed_10m=[3] * 24,
        request={},
        fetched_at=NOW - timedelta(hours=1),
        sha256="c" * 64,
    )


class _ForecastDetailsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_section = False
        self._section_depth = 0
        self._in_facts = False
        self._tag: str | None = None
        self._buffer: list[str] = []
        self._term: str | None = None
        self.entries: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "section":
            if self._in_section:
                self._section_depth += 1
            elif attr_map.get("aria-labelledby") == "forecast-details-title":
                self._in_section = True
                self._section_depth = 1
        elif self._in_section and tag == "dl" and "facts" in (attr_map.get("class") or "").split():
            self._in_facts = True
        elif self._in_facts and tag in ("dt", "dd"):
            self._tag = tag
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "section" and self._in_section:
            self._section_depth -= 1
            if self._section_depth == 0:
                self._in_section = False
                self._in_facts = False
        elif tag == "dl" and self._in_facts:
            self._in_facts = False
        elif self._in_facts and tag == self._tag:
            text = " ".join("".join(self._buffer).split())
            if tag == "dt":
                self._term = text
            elif tag == "dd" and self._term is not None:
                self.entries[self._term] = text
                self._term = None
            self._tag = None
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._tag is not None:
            self._buffer.append(data)


def _forecast_detail_entries(html: str) -> dict[str, str]:
    parser = _ForecastDetailsParser()
    parser.feed(html)
    return parser.entries


@pytest.mark.parametrize(
    (
        "language",
        "altitude_label",
        "history_label",
        "waiting",
        "old_missing",
        "from_weather",
        "set_auto",
        "set_by",
        "corrected_by",
    ),
    [
        (
            "en",
            "Altitude (m)",
            "Use data from",
            "Waiting for weather data.",
            "Forecast details missing.",
            "From weather data",
            "Set automatically",
            "Set by {actor} on {date}",
            "Corrected by {actor} on {date}",
        ),
        (
            "tr",
            "Rak\u0131m (m)",
            "Verilerin kullan\u0131laca\u011f\u0131 ilk g\u00fcn",
            "Hava verileri bekleniyor.",
            "Tahmin bilgileri eksik.",
            "Hava verilerinden",
            "Otomatik belirlendi",
            "{date} tarihinde {actor} taraf\u0131ndan girildi",
            "{date} tarihinde {actor} taraf\u0131ndan d\u00fczeltildi",
        ),
    ],
)
@override_settings(PYRACAST_OPENMETEO_API_KEY=provider_key("WEATHER"))
def test_console_plant_review_renders_waiting_state_and_per_value_provenance(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    altitude_label: str,
    history_label: str,
    waiting: str,
    old_missing: str,
    from_weather: str,
    set_auto: str,
    set_by: str,
    corrected_by: str,
) -> None:
    quiet_now = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: quiet_now)
    date_today = "10 December 2026" if language == "en" else "10 Aral\u0131k 2026"
    date_yesterday = "9 December 2026" if language == "en" else "9 Aral\u0131k 2026"
    auto_history_text = "10 December 2025" if language == "en" else "10 Aral\u0131k 2025"
    new_history_text = "12 December 2025" if language == "en" else "12 Aral\u0131k 2025"
    migrated_history_text = "4 December 2025" if language == "en" else "4 Aral\u0131k 2025"

    # State 1: brand-new waiting plant (plain waiting text, no warning callout, no edit form).
    system, plant = approved_plant()
    CollectionJob.objects.update(status=CollectionJobStatus.SUCCEEDED)
    client1, admin1 = verified_admin()
    path = f"/admin/plants/{system.region.pk}/"
    html = client1.get(path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert f'<p class="row-meta">{waiting}</p>' in html
    assert old_missing not in html
    assert f'<p class="callout callout--warn">{waiting}</p>' not in html
    assert "save_forecast_details" not in html
    assert _forecast_detail_entries(html) == {}

    # State 2: system rev 1 written via reconcile -> weather/automatic provenance and edit form.
    _seed_cell_run(system.region.latitude, system.region.longitude, 812.0)
    dict(phases(register_actors(StubBroker()), quiet_now))["reconcile"]()
    html = client1.get(path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert waiting not in html
    assert _forecast_detail_entries(html) == {
        altitude_label: f"812 \u00b7 {from_weather}",
        history_label: f"{auto_history_text} \u00b7 {set_auto}",
    }
    assert "save_forecast_details" in html

    # State 3a: admin1 corrects altitude only (812 -> 830); history_from stays automatic.
    auto_history = PlantMethodFacts.objects.get(plant=plant, revision=1).history_from
    fields = form_fields(html.encode(), ACTION)
    saved = client1.post(
        path,
        fields
        | {
            "action": ACTION,
            "facts-altitude_m": "830",
            "facts-history_from": auto_history.isoformat(),
            "facts-reason": "Survey altitude",
        },
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert saved.status_code == 302, saved.content
    admin1_corrected = corrected_by.format(actor=admin1.username, date=date_today)
    html = client1.get(path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert _forecast_detail_entries(html) == {
        altitude_label: f"830 \u00b7 {admin1_corrected}",
        history_label: f"{auto_history_text} \u00b7 {set_auto}",
    }
    assert from_weather not in html

    # State 3b: admin2 edits history_from only; altitude stays attributed to admin1.
    client2, admin2 = verified_admin()
    admin2_corrected = corrected_by.format(actor=admin2.username, date=date_today)
    fields = form_fields(html.encode(), ACTION)
    new_history = (auto_history + timedelta(days=2)).isoformat()
    saved = client2.post(
        path,
        fields
        | {
            "action": ACTION,
            "facts-altitude_m": "830",
            "facts-history_from": new_history,
            "facts-reason": "Adjust history start",
        },
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert saved.status_code == 302, saved.content
    html = client2.get(path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert _forecast_detail_entries(html) == {
        altitude_label: f"830 \u00b7 {admin1_corrected}",
        history_label: f"{new_history_text} \u00b7 {admin2_corrected}",
    }
    assert set_auto not in html

    # State 3c: admin2 reverts altitude back to 812; stays attributed to admin2, not weather data.
    fields = form_fields(html.encode(), ACTION)
    saved = client2.post(
        path,
        fields
        | {
            "action": ACTION,
            "facts-altitude_m": "812",
            "facts-history_from": new_history,
            "facts-reason": "Revert to weather altitude",
        },
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert saved.status_code == 302, saved.content
    html = client2.get(path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert from_weather not in html
    assert _forecast_detail_entries(html) == {
        altitude_label: f"812 \u00b7 {admin2_corrected}",
        history_label: f"{new_history_text} \u00b7 {admin2_corrected}",
    }

    # State 1b: moved plant without cell-B facts shows plain waiting text and keeps edit form.
    move(system)
    html = client1.get(path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert f'<p class="row-meta">{waiting}</p>' in html
    assert f'<span class="muted">{waiting}</span>' in html
    assert _forecast_detail_entries(html) == {
        altitude_label: waiting,
        history_label: f"{new_history_text} \u00b7 {admin2_corrected}",
    }
    assert old_missing not in html
    assert "save_forecast_details" in html

    # State 4: initial person revision (migrated live-plant shape) uses "Set by ...", never
    # "Corrected by ...", and a second admin editing altitude only leaves history_from "Set by ...".
    live_system, live_plant = approved_plant(label="live")
    facts(live_plant, admin1, revision=1)
    admin1_set = set_by.format(actor=admin1.username, date=date_yesterday)
    live_path = f"/admin/plants/{live_system.region.pk}/"
    html = client1.get(live_path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert _forecast_detail_entries(html) == {
        altitude_label: f"812 \u00b7 {admin1_set}",
        history_label: f"{migrated_history_text} \u00b7 {admin1_set}",
    }
    assert corrected_by.format(actor=admin1.username, date=date_yesterday) not in html

    fields = form_fields(html.encode(), ACTION)
    saved = client2.post(
        live_path,
        fields
        | {
            "action": ACTION,
            "facts-altitude_m": "845",
            "facts-history_from": HISTORY.isoformat(),
            "facts-reason": "Second survey",
        },
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert saved.status_code == 302, saved.content
    html = client2.get(live_path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert _forecast_detail_entries(html) == {
        altitude_label: f"845 \u00b7 {admin2_corrected}",
        history_label: f"{migrated_history_text} \u00b7 {admin1_set}",
    }


@pytest.mark.parametrize(
    ("language", "waiting", "pending", "altitude"),
    [
        (
            "en",
            "Waiting for weather data.",
            "Weather data ready; recording forecast details.",
            "Altitude (m)",
        ),
        (
            "tr",
            "Hava verileri bekleniyor.",
            "Hava verileri haz\u0131r; tahmin bilgileri kaydedilecek.",
            "Rak\u0131m (m)",
        ),
    ],
    ids=["en", "tr"],
)
@override_settings(PYRACAST_OPENMETEO_API_KEY=provider_key("WEATHER"))
def test_console_distinguishes_held_weather_from_recorded_details(
    language: str, waiting: str, pending: str, altitude: str
) -> None:
    system, plant = approved_plant()
    client, _ = verified_admin()
    path = f"/admin/plants/{plant.region_id}/"

    def review() -> str:
        page = client.get(path, HTTP_ACCEPT_LANGUAGE=language)
        assert page.status_code == 200
        html = page.content.decode()
        assert ACTION not in html
        assert _forecast_detail_entries(html) == {}
        return html

    html = review()
    assert f'<p class="row-meta">{waiting}</p>' in html
    assert pending not in html
    seed_hosted_run(
        model="gfs_global",
        kind="fixed_24h",
        first_hour=NOW.replace(hour=0, minute=0),
        hour_count=24,
        latitude=40,
        longitude=29,
        mode="paid",
        cell_latitude=40,
        cell_longitude=29,
        elevation_m=810,
        ghi=[None] * 24,
        dni=[None] * 24,
        dhi=[None] * 24,
        temperature_2m=[None] * 24,
        wind_speed_10m=[3] * 24,
        request={},
        fetched_at=NOW - timedelta(hours=2),
        sha256="b" * 64,
    )
    html = review()
    assert f'<p class="row-meta">{waiting}</p>' in html
    assert pending not in html
    _seed_cell_run(40, 29, 812)
    html = review()
    assert f'<p class="row-meta">{pending}</p>' in html
    assert waiting not in html
    assert "<dd>812" not in html
    facts(plant, system.admin)
    move(system)
    hosted_altitude(680, NOW, "paid")
    page = client.get(path, HTTP_ACCEPT_LANGUAGE=language)
    html = page.content.decode()
    assert f'<p class="row-meta">{pending}</p>' in html
    assert _forecast_detail_entries(html)[altitude] == waiting
    assert float(page.context["facts_form"]["altitude_m"].value()) == 680

    _, berlin = approved_plant(label="berlin")
    path = f"/admin/plants/{berlin.region_id}/"
    Region.objects.filter(pk=berlin.region_id).update(timezone="Europe/Berlin")
    html = client.get(path, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert waiting not in html
    assert pending not in html
