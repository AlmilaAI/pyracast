from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.accounts.models import Membership, Tenant, UserLanguagePreference, WorkspaceRole
from pyracast.forecast_method import blend, levels
from pyracast.forecast_method.contract import ChainMatrices, Member
from pyracast.forecast_method.open_blend import build_world, issue_day, world_hours
from pyracast.metering.code_state import MarketCodeReadiness
from pyracast.method_forecasts.payloads import day_diagnostics
from pyracast.method_forecasts.readiness import (
    PlantReadinessInput,
    ProgressBasis,
    StoredHistoryProgress,
    forecast_reasons_for_state,
)
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.capacity import CapacityArray, Row
from pyracast.plants.models import (
    ArrayPlacement,
    MethodIssue,
    MountKind,
    Plant,
    PlantRegimeEvidence,
    ProductionObservation,
)
from pyracast.plants.production_import_runtime import deliver_production_import
from pyracast.platform_admin.plant_reasons import console_reason_texts
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.delivery_health import answering_broker, health_count
from tests.support.domain import NOW
from tests.support.method_issues import (
    HISTORY_FROM,
    TRACKING_ARRAYS,
    capacity_of,
    enroll,
    neutral_plant,
)
from tests.support.open_blend import sub_steps, synthetic_day_inputs

pytestmark = pytest.mark.django_db(transaction=True)


def _sites(plant: Plant) -> str:
    return f"/api/tenants/{plant.region.tenant_id}/sites/"


def _parameters(client: Client, plant: Plant) -> dict[str, Any]:
    response = client.get(_sites(plant))
    assert response.status_code == 200, response.content
    return next(
        s["plant"]["parameters"] for s in response.json()["results"] if s["id"] == plant.region_id
    )


def _forecast(client: Client, plant: Plant, day: date | None = None) -> list[dict[str, Any]]:
    base = f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
    url = f"{base}/plants/{plant.pk}/forecast/"
    response = client.get(url, {"date": (day or NOW.date()).isoformat()})
    assert response.status_code == 200, response.content
    assert "forecast_reasons" in response.json()
    return list(response.json()["forecast_reasons"])


@pytest.mark.parametrize(
    ("answers", "codes"),
    [
        (
            {"mount_card": "other", "mount_other": "Facade", "permitted_power_mw": None},
            ["export_limit_not_known", "no_production_data", "unsupported_mounting"],
        ),
        ({"permitted_power_mw": None}, ["export_limit_not_known", "no_production_data"]),
        (
            {"licence_choice": "unlicensed_all_grid", "seller": None, "permitted_power_mw": None},
            ["export_limit_not_known", "no_production_data"],
        ),
        *[
            (
                {
                    "licence_choice": "unlicensed_own_site",
                    "seller": None,
                    "permitted_power_mw": None,
                    "zero_export_device": answer,
                },
                ["missing_inverter_capacity", "no_production_data"]
                + (["export_limit_zero"] if answer == "yes" else []),
            )
            for answer in ("yes", "no", "not_sure")
        ],
        (
            {"licence_choice": "unlicensed_own_site", "seller": None, "zero_export_device": "yes"},
            ["no_production_data", "export_limit_zero"],
        ),
        *[
            (
                {"mount_card": mount, "direction": direction},
                ["undeclared_array_direction", "no_production_data"],
            )
            for mount in ("roof", "ground_fixed")
            for direction in ("not_sure", "several_directions")
        ],
        *[
            ({"site_equipment": equipment}, ["no_production_data", "unsupported_site_equipment"])
            for equipment in ("storage", "other_generation", "both")
        ],
    ],
)
def test_registration_and_approved_forecast_share_dated_layout_facts(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any], codes: list[str]
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    answering_broker(monkeypatch)
    tenant = Tenant.objects.create(name="Sun")
    member = User.objects.create(username="owner")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(member)
    url = f"/api/tenants/{tenant.pk}/sites/"
    payload = {
        "name": "Solar",
        "latitude": 38.5,
        "longitude": 32.5,
        "mount_card": "tracker",
        "licence_choice": "licensed",
        "seller": "self",
        "dc_capacity_mw": 12,
        "permitted_power_mw": 10,
        "production_start": "2025-10-01",
        "site_equipment": "none",
        **answers,
    }
    preview = client.post(url + "preview/", payload, content_type="application/json")
    assert preview.status_code == 200, preview.content
    reasons = preview.json().get("forecast_reasons", [])
    assert [r["code"] for r in reasons] == codes
    production = next(r for r in reasons if r["code"] == "no_production_data")
    licensed = payload["licence_choice"] == "licensed"
    assert (production["remedy"], production["after_approval"]) == (
        ("market_code", False) if licensed else ("production_file", True)
    )
    if licensed:
        with_code = client.post(
            url + "preview/", payload | {"eic": "40X000000000001R"}, content_type="application/json"
        )
        assert with_code.status_code == 200
        assert with_code.json()["forecast_reasons"] == [r for r in reasons if r["first_day"]]
    layout = [r for r in reasons if r["first_day"]]
    assert [r["first_day"] for r in layout] == ["2025-10-01"] * (len(codes) - 1)
    for reason in layout:
        if reason["code"] == "undeclared_array_direction":
            assert reason["actor"] == "workspace_admin"
            reason["actor"] = "platform_admin"
        if reason["code"] == "missing_inverter_capacity":
            assert reason["missing_field"] == "inverter_capacity"
    sent = client.post(url, payload, content_type="application/json")
    assert sent.status_code == 201, sent.content
    plant = Plant.objects.get(region_id=sent.json()["id"])
    pending = _parameters(client, plant)["forecast_reasons"]
    assert [r for r in pending if r["first_day"]] == layout
    assert "in_review" in [r["code"] for r in pending]
    console, operator = verified_admin()
    PlantRegimeEvidence.objects.create(
        plant=plant, kind="epdk_licence", reference="DOC", checked_by=operator, checked_at=NOW
    )
    approve_region(operator, plant.region_id, NOW, verified_market_code=False)
    approved = _forecast(client, plant)
    assert approved == _parameters(client, plant)["forecast_reasons"]
    assert [r for r in approved if r["first_day"]] == layout
    assert health_count("plants_not_forecast_yet", NOW) == 1
    for lang, prefix in (
        ("en", "From 1 October 2025:"),
        ("tr", "1 Ekim 2025 tarihinden itibaren:"),
    ):
        UserLanguagePreference.objects.update_or_create(user=operator, defaults={"language": lang})
        for path in (
            "/admin/plants/?issue=plants_not_forecast_yet",
            f"/admin/plants/{plant.region_id}/",
        ):
            html = console.get(path).content.decode()
            assert prefix in html


@pytest.mark.parametrize("mount", [None, MountKind.OTHER])
def test_past_row_owns_its_refusal_facts(
    monkeypatch: pytest.MonkeyPatch, mount: str | None
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)

    def arrays(kind: str) -> tuple[CapacityArray, ...]:
        return (
            CapacityArray(
                dc_share=Decimal("1"),
                placement=ArrayPlacement.GROUND,
                mount=kind,
                other_description="Facade" if kind == "other" else "",
            ),
        )

    enroll(
        system,
        plant,
        monkeypatch,
        at=NOW,
        rows=(
            Row(1, HISTORY_FROM, None, 90, arrays=arrays(mount) if mount else TRACKING_ARRAYS),
            Row(2, date(2026, 1, 1), 70, 90, arrays=arrays("other") if mount else TRACKING_ARRAYS),
        ),
    )
    client = Client()
    client.force_login(system.member)
    reasons = _parameters(client, plant).get("forecast_reasons", [])
    assert [r["code"] for r in reasons] == ["export_limit_not_known", "no_production_data"] + (
        ["unsupported_mounting"] if mount else []
    )
    assert reasons[0]["missing_field"] == "export_limit"
    assert {r["first_day"] for r in reasons if r["first_day"]} == {HISTORY_FROM.isoformat()}
    if mount:
        assert (reasons[-1]["mount_kind"], reasons[-1]["other_description"]) == (
            mount,
            "Facade" if mount == "other" else None,
        )
    assert _forecast(client, plant) == reasons


def test_first_live_forecast_and_alarm_follow_the_current_meter_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Member as WorkspaceMember
    from pyracast.plants.models import MethodIssueOrigin
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from tests.support.domain import declared_start
    from tests.support.retrospective import held_issue

    system, plant = neutral_plant(monkeypatch)
    now = NOW + timedelta(days=5)
    yesterday = now - timedelta(days=1)
    tomorrow = now.date() + timedelta(days=1)
    facts = enroll(
        system,
        plant,
        monkeypatch,
        at=NOW,
        rows=(Row(1, HISTORY_FROM, 70, 92, inverter_capacity_mw=70, arrays=TRACKING_ARRAYS),),
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    client = Client()
    client.force_login(system.member)
    held_issue(
        facts, day=now.date(), slot=yesterday, issued_at=yesterday, origin=MethodIssueOrigin.LIVE
    )
    assert _forecast(client, plant, tomorrow) == []
    counts = delivery_health(now).counts
    assert (counts["plants_not_forecast_yet"], counts["tomorrow_missing"]) == (0, 1)

    plant = revise_plant(
        WorkspaceMember(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis="ac_generation",
        ),
    )
    reasons = _forecast(client, plant, tomorrow)
    assert [(r["code"], r["remedy"]) for r in reasons] == [
        ("no_production_data", "production_file")
    ]
    assert _parameters(client, plant)["forecast_reasons"] == reasons
    counts = delivery_health(now).counts
    assert (counts["plants_not_forecast_yet"], counts["tomorrow_missing"]) == (1, 0)
    assert counts["forecasts_stopped"] == 1

    facts.plant = plant
    held_issue(facts, day=tomorrow, slot=now, issued_at=now, origin=MethodIssueOrigin.LIVE)
    assert _parameters(client, plant)["forecast_reasons"] == []
    counts = delivery_health(now).counts
    assert (counts["plants_not_forecast_yet"], counts["tomorrow_missing"]) == (0, 0)


def test_issuing_plant_adds_no_meter_queries_to_a_warming_plant(
    monkeypatch: pytest.MonkeyPatch, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    from pyracast.method_forecasts.readiness import (
        ForecastReason,
        ForecastWaitCode,
        plants_forecast_reasons,
        with_readiness,
    )
    from pyracast.plants.models import MethodIssueOrigin
    from tests.support.metering import connect
    from tests.support.retrospective import held_issue

    system, issuing = neutral_plant(monkeypatch, label="issuing")
    connect(issuing, system.admin)
    issuing.refresh_from_db()
    facts = enroll(system, issuing, monkeypatch, at=NOW)
    held_issue(facts, day=NOW.date(), slot=NOW, issued_at=NOW, origin=MethodIssueOrigin.LIVE)
    other, warming = neutral_plant(monkeypatch, label="warming")
    enroll(other, warming, monkeypatch, at=NOW)
    assert warming.current_configuration is not None
    ProductionObservation.objects.create(
        plant=warming,
        configuration=warming.current_configuration,
        measurement_basis="net_export",
        starts_at=NOW - timedelta(hours=1),
        ends_at=NOW,
        energy_mwh=2,
        quality="valid",
        source="manual",
        recorded_by=other.member,
    )
    plants = with_readiness(Plant.objects.all(), NOW).in_bulk([issuing.pk, warming.pk])
    with django_assert_num_queries(2):
        assert plants_forecast_reasons(list(plants.values()), now=NOW) == {
            issuing.pk: (),
            warming.pk: (ForecastReason(ForecastWaitCode.GATHERING_HISTORY),),
        }
    # Its newest check alone: a level above the declared power also stops an issuing plant.
    with django_assert_num_queries(1):
        assert plants_forecast_reasons([plants[issuing.pk]], now=NOW) == {issuing.pk: ()}


def test_only_committed_import_values_clear_the_production_data_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    enroll(system, plant, monkeypatch, at=NOW - timedelta(days=4))
    client = Client()
    client.force_login(system.member)
    before = _forecast(client, plant)
    assert [reason["code"] for reason in before] == ["no_production_data"]
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{plant.region_id}/"
        f"plants/{plant.pk}/production/imports/"
    )
    data = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
    upload = client.post(url, {"file": SimpleUploadedFile("meter.csv", data)})
    assert upload.status_code == 201
    job_id = upload.json()["id"]
    detail = f"{url}{job_id}/"

    def deliver() -> dict[str, Any]:
        deliver_production_import(
            job_id, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        return dict(client.get(detail).json())

    assert _forecast(client, plant) == before
    review = deliver()
    assert review["status"] == "review"
    assert _forecast(client, plant) == before
    confirmed = client.post(
        f"{detail}confirm/",
        {"review_version": review["review_version"]},
        content_type="application/json",
    )
    assert confirmed.json()["status"] == "queued"
    received = {"remedy": "production_file_received", "actor": "none"}
    assert _forecast(client, plant) == [{**before[0], **received}]
    finished = deliver()
    assert finished["status"] == "succeeded"
    assert finished["progress"]["written"] == 1
    assert [reason["code"] for reason in _forecast(client, plant)] == ["gathering_history"]


def test_missing_readings_and_weather_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    client = Client()
    client.force_login(system.member)
    reasons = _parameters(client, plant).get("forecast_reasons", [])
    assert [r["code"] for r in reasons] == ["no_production_data", "waiting_for_weather_data"]
    assert reasons[0]["remedy"] == "production_file_or_market_code"
    assert _forecast(client, plant) == reasons
    from pyracast.hosted_weather.models import WeatherFeed
    from pyracast.regions.models import Region

    enroll(system, plant, monkeypatch, at=NOW - timedelta(days=4))
    from tests.support.weather_loads import weather_feed

    weather_feed(plant)
    assert WeatherFeed.objects.count() == 1
    waiting = _forecast(client, plant)
    assert [r["code"] for r in waiting] == ["no_production_data"]
    assert waiting == _parameters(client, plant)["forecast_reasons"]
    for status in ("suspended", "rejected"):
        Region.objects.filter(pk=system.region.pk).update(status=status)
        assert _forecast(client, plant) == []


@pytest.mark.parametrize("sparse", [True, False])
def test_method_counts_only_eligible_hours_on_each_member(sparse: bool) -> None:
    days = 7 if sparse else 40
    meter = np.full((days, 24), np.nan)
    if sparse:
        meter[:, :3] = 8
        meter[0, 3:6] = 8
    else:
        meter[:, :12] = 8
    inputs = synthetic_day_inputs(days, meter)
    hours = len(world_hours(inputs))
    daylight = np.arange(hours) % 24 < 12
    world = build_world(inputs, daylight, np.full(hours, 30.0))
    power = sub_steps(np.where(daylight, 10.0, 0.0))
    clear = sub_steps(np.where(np.arange(hours) % 24 < 10, 10.0, 0.0))
    chains = {member: ChainMatrices(power, clear) for member in Member}
    result = issue_day(world, chains, inputs.target_days[0])
    assert result.status == ("short_meter_history" if sparse else "short_analog_history")
    assert day_diagnostics(result).get("history_progress") == {
        "stage": result.status,
        "member_meter_counts": [[days, 24 if sparse else 480]] * 2,
    }


@pytest.mark.parametrize("change", ["facts", "capacity", "configuration", "failure", "revert"])
def test_latest_check_uses_one_members_days_and_hours_and_live_thresholds(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=3))
    client = Client()
    client.force_login(system.member)

    def reading(at: datetime) -> ProductionObservation:
        assert plant.current_configuration is not None
        return ProductionObservation.objects.create(
            plant=plant,
            configuration=plant.current_configuration,
            measurement_basis="net_export",
            starts_at=at,
            ends_at=at + timedelta(hours=1),
            energy_mwh=2,
            quality="valid",
            source="manual",
            recorded_by=system.member,
            is_current=True,
        )

    reading(NOW - timedelta(days=400))
    assert _forecast(client, plant)[0]["code"] == "no_production_data"
    head = reading(NOW - timedelta(days=2))
    reasons = _parameters(client, plant).get("forecast_reasons", [])
    assert [r["code"] for r in reasons] == ["gathering_history"]
    assert reasons[0]["progress"] is None
    issued = NOW - timedelta(hours=15)

    def check(minutes: int, status: str, block: dict[str, object] | None = None) -> MethodIssue:
        at = issued + timedelta(minutes=minutes)
        return MethodIssue.objects.create(
            plant=plant,
            capacity=capacity_of(plant),
            facts=facts,
            configuration=plant.current_configuration,
            version="open-blend-v7",
            slot_at=at,
            issued_at=at,
            reference_at=at,
            target_date=NOW.date(),
            cutoff_at=NOW,
            mode="paid",
            status=status,
            diagnostics={} if block is None else {"history_progress": {"stage": status, **block}},
        )

    sparse: dict[str, object] = {
        "member_meter_counts": [[8, 48], [7, 21], [6, 42]],
    }
    row = check(0, "short_meter_history", sparse)
    expected = {
        "basis": "measured",
        "meter_days": 6,
        "required_meter_days": 7,
    }
    assert _forecast(client, plant)[0]["progress"] == expected
    assert _forecast(client, plant, NOW.date() - timedelta(days=1)) == []
    if change == "revert":
        head.is_current = False
        head.save(update_fields=["is_current"])
        old = head.pk
        head.pk = None
        head.is_current = True
        head.is_reverted = True
        head.supersedes_id = old
        head.save()
        assert _forecast(client, plant)[0]["code"] == "no_production_data"
        return
    if change == "facts":
        from pyracast.method_forecasts.operator import store_facts

        store_facts(
            system.admin,
            plant,
            1000,
            NOW.date() - timedelta(days=5),
            "Narrow history",
            expected_revision=facts.revision,
            region_revision=system.region.revision,
        )
    elif change == "capacity":
        from tests.support.method_issues import count_stations

        count_stations(plant, system.admin, NOW)
    elif change == "configuration":
        from pyracast.accounts.authorization import Member as WorkspaceMember
        from pyracast.plants.operations import revise_plant
        from pyracast.plants.parameters import PlantParameters

        assert plant.current_configuration is not None
        plant = revise_plant(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                name=plant.name,
                production_start=plant.current_configuration.production_start - timedelta(days=1),
            ),
        )
        assert plant.current_configuration_id != row.configuration_id
    if change != "failure":
        (current,) = _forecast(client, plant)
        assert current["code"] == "gathering_history"
        assert current["progress"] is None
        return

    reading(NOW - timedelta(hours=2))
    assert _parameters(client, plant)["forecast_reasons"][0]["progress"] == expected
    check(
        10,
        "short_analog_history",
        {"member_meter_counts": [[25, 250], [26, 260]], "daylight_hours": 212},
    )
    assert _forecast(client, plant)[0]["progress"] == expected | {"meter_days": 25}
    console, operator = verified_admin()
    listing = "/admin/plants/?issue=plants_not_forecast_yet"
    assert b"Gathering history: 7 of 7 days, as of 9 November." in console.get(listing).content
    UserLanguagePreference.objects.update_or_create(user=operator, defaults={"language": "tr"})
    assert "7 / 7 gün." in console.get(listing).content.decode()
    UserLanguagePreference.objects.update_or_create(user=operator, defaults={"language": "en"})
    check(20, "short_meter_history", sparse)
    monkeypatch.setattr(blend, "MIN_MEMBERS", 1)
    assert _forecast(client, plant)[0]["progress"] == expected | {"meter_days": 8}
    assert b"Gathering history: 7 of 7 days, as of 9 November." in console.get(listing).content
    monkeypatch.setattr(levels, "MIN_METER_DAYS", 9)
    monkeypatch.setattr(levels, "MIN_METER_HOURS", 50)
    assert _forecast(client, plant)[0]["progress"] == expected | {
        "required_meter_days": 9,
        "meter_days": 8,
    }
    assert (
        b"Gathering history: 8 of 9 days, 48 of 50 hours, as of 9 November."
        in console.get(listing).content
    )
    check(30, "too_few_members")
    assert _forecast(client, plant)[0]["progress"] is None
    invalid_counts: list[tuple[str, dict[str, object]]] = [
        ("short_meter_history", {}),
        ("short_meter_history", {"member_meter_counts": []}),
        ("short_meter_history", {"member_meter_counts": [[1, True]]}),
        ("facts_incomplete", {}),
    ]
    check(40, "short_meter_history")
    assert _forecast(client, plant)[0]["progress"] is None
    for minutes, (stage, block) in enumerate(invalid_counts, 50):
        check(minutes, stage, block)
        assert _forecast(client, plant)[0]["progress"] is None


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("surface", ["sites", "health"])
def test_open_market_jobs_do_not_add_queries_per_plant(
    monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    from pyracast.accounts.authorization import Member as WorkspaceMember
    from pyracast.epias import EpiasPlant
    from pyracast.incidents.operations import save_incident
    from pyracast.metering.models import EpiasCollectionJob
    from pyracast.plants.capacity import Values
    from pyracast.plants.operations import create_plant
    from pyracast.plants.parameters import PlantParameters
    from pyracast.regions.operations import submit_region
    from tests.support.budgets import assert_scale_invariant
    from tests.support.metering import FixtureClient, connect
    from tests.support.provisional_measurements import acquisition

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    answering_broker(monkeypatch)
    tenant = Tenant.objects.create(name="Connected")
    member = User.objects.create(username="manager")
    operator = User.objects.create(username="operator", is_staff=True, is_superuser=True)
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(member)
    first = NOW.date() - timedelta(days=2)
    actor = WorkspaceMember(member)
    plants: list[Plant] = []

    class Directory(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return tuple(
                EpiasPlant(i, f"40X{i:012d}R", f"Array {i}", "Solar") for i in range(1, 21)
            )

    directory = Directory()

    def seed(size: int) -> None:
        for identity in directory.list_plants()[len(plants) : len(plants) + size]:
            index = len(plants)
            region = submit_region(
                actor, tenant.pk, name=f"Location {index}", latitude=38 + index * 0.01, longitude=32
            )
            plant = create_plant(
                actor,
                tenant.pk,
                region.pk,
                PlantParameters(production_start=first, name=f"Array {index}"),
                Values(80, 100, first, mounting_type="tracking"),
            )
            approve_region(operator, region.pk, NOW, verified_market_code=False)
            plant.refresh_from_db()
            link = connect(plant, operator, directory, identity=identity)
            assert EpiasCollectionJob.objects.filter(connection=link).exists()
            plant.refresh_from_db()
            configuration = plant.current_configuration
            assert configuration is not None
            if index == 1:
                acquisition((configuration, link), day=first, complete=True)
            if index % 2 == 0:
                start = NOW - timedelta(days=1)
                end = start + timedelta(hours=1)
                ProductionObservation.objects.create(
                    plant=plant,
                    configuration=configuration,
                    measurement_basis="net_export",
                    code_run=configuration.code_run,
                    starts_at=start,
                    ends_at=end,
                    quality="valid",
                    energy_mwh=2,
                    source="manual",
                    recorded_by=member,
                )
                save_incident(
                    actor,
                    tenant.pk,
                    region.pk,
                    plant.pk,
                    kind="grid",
                    title="Stopped",
                    notes="",
                    starts_at=start,
                    ends_at=end,
                    effect="plant_stopped",
                    stations_out=[],
                    available_dc_mw=None,
                )
            plants.append(plant)
        action()

    def action() -> None:
        if surface == "health":
            assert delivery_health(NOW).counts["plants_not_forecast_yet"] == len(plants)
        else:
            response = client.get(_sites(plants[0]))
            assert response.status_code == 200
            sites = response.json()["results"]
            assert len(sites) == len(plants)
            for site in sites:
                assert [
                    reason["code"] for reason in site["plant"]["parameters"]["forecast_reasons"]
                ] == ["waiting_for_weather_data"]

    assert_scale_invariant(seed, action, small=2, large=20)


def test_readiness_omits_missing_geometry_and_keeps_specific_mount_facts() -> None:
    from dataclasses import replace

    row = Row(1, HISTORY_FROM, 70, 90, arrays=TRACKING_ARRAYS)
    state = PlantReadinessInput(
        timezone_name="Europe/Istanbul",
        region_status="approved",
        has_configuration=True,
        measurement_basis="net_export",
        rows=(row,),
    )
    for change in [
        replace(state, measurement_basis=None),
        replace(state, has_configuration=False),
        replace(state, has_ever_issued=True),
        replace(state, timezone_name="Europe/Berlin"),
        replace(state, region_status="suspended"),
        replace(state, region_status="rejected"),
    ]:
        assert forecast_reasons_for_state(change) == ()
    for array in [
        CapacityArray(Decimal(1), "ground", "dual_axis"),
        replace(TRACKING_ARRAYS[0], gamma_pdc=None),
        replace(TRACKING_ARRAYS[0], thermal_class=None),
    ]:
        assert (
            forecast_reasons_for_state(replace(state, rows=(replace(row, arrays=(array,)),))) == ()
        )
    for kind, expected in [
        ("fixed", "undeclared_array_direction"),
        ("other", "unsupported_mounting"),
    ]:
        array = CapacityArray(dc_share=Decimal("1"), placement=ArrayPlacement.GROUND, mount=kind)
        reasons = forecast_reasons_for_state(
            replace(state, has_meter_evidence=True, rows=(replace(row, arrays=(array,)),))
        )
        assert len(reasons) == 1
        reason = reasons[0]
        assert (reason.code, reason.first_day, reason.other_description) == (
            expected,
            HISTORY_FROM,
            None,
        )
    for connection, remedy in [
        (MarketCodeReadiness("held"), "market_code_held"),
        (MarketCodeReadiness(proposal_state="needs_review"), "market_code_review"),
        (MarketCodeReadiness(proposal_state="not_found"), "market_code_correct"),
    ]:
        reasons = forecast_reasons_for_state(replace(state, market_code=connection))
        assert len(reasons) == 2
        reason, weather = reasons[0], reasons[1]
        assert (reason.remedy, weather.code) == (remedy, "waiting_for_weather_data")
        assert console_reason_texts(reason)[0].startswith("No production data yet")
    reasons = forecast_reasons_for_state(
        replace(state, has_facts_in_cell=True, has_meter_evidence=True)
    )
    assert [reason.code for reason in reasons] == ["gathering_history"]
    assert console_reason_texts(reasons[0]) == (
        "Forecasting starts once 7 days of output are available.",
    )


def test_every_production_data_remedy_has_console_reason_text() -> None:
    from pyracast.method_forecasts.readiness import (
        ForecastReason,
        ForecastReasonActor,
        ForecastWaitCode,
        ProductionDataRemedy,
    )

    for remedy in ProductionDataRemedy:
        reason = ForecastReason(
            code=ForecastWaitCode.NO_PRODUCTION_DATA,
            actor=ForecastReasonActor.NONE,
            remedy=remedy,
        )
        texts = console_reason_texts(reason)
        assert texts
        assert all(isinstance(text, str) and text.strip() for text in texts)


@pytest.mark.parametrize(
    ("change", "asked"),
    [
        ({}, True),
        ({"market_code": MarketCodeReadiness("connected")}, False),
        ({"market_code": MarketCodeReadiness(proposal_state="accepted")}, False),
        (
            {
                "market_code": MarketCodeReadiness("connected"),
                "measurement_basis": "ac_generation",
            },
            True,
        ),
        ({"has_confirmed_file": True}, False),
        ({"counts": (9, 30)}, True),
        ({"counts": (9, 90)}, False),
    ],
    ids=["file", "meter", "accepted-code", "factory", "file-waiting", "few-hours", "enough"],
)
def test_a_short_record_asks_for_a_longer_file_where_no_meter_fills_it(
    change: dict[str, Any], asked: bool
) -> None:
    counts = change.pop("counts", (3, 30))
    row = Row(1, HISTORY_FROM, 80, 90, inverter_capacity_mw=80, arrays=TRACKING_ARRAYS)
    reasons = forecast_reasons_for_state(
        PlantReadinessInput(
            **{
                "timezone_name": "Europe/Istanbul",
                "region_status": "approved",
                "has_configuration": True,
                "measurement_basis": "net_export",
                "rows": (row,),
                "has_facts_in_cell": True,
                "has_meter_evidence": True,
                "stored_progress": StoredHistoryProgress(
                    ProgressBasis.MEASURED, (counts,) * 4, NOW.date()
                ),
                **change,
            }
        )
    )
    assert [reason.code for reason in reasons] == ["gathering_history"]
    reason = reasons[0]
    assert (reason.actor, reason.remedy) == (
        ("workspace_admin", "production_file") if asked else ("none", None)
    )
    assert reason.progress is not None
    assert console_reason_texts(reason)[0].startswith(
        f"Gathering history: {min(counts[0], 7)} of 7 days"
    )


def test_joint_progress_needs_enough_members_and_respects_zero_gates() -> None:
    from pyracast.method_forecasts.readiness import select_joint_member_progress

    for minimum in (0, 2):
        assert select_joint_member_progress(
            [(7, 40)], required_days=7, required_hours=40, min_members=minimum
        ) == (0, 0)
    assert select_joint_member_progress(
        [(4, 34)], required_days=0, required_hours=0, min_members=1
    ) == (4, 34)


@pytest.mark.parametrize(
    "invalid", ["available_at", "collected_at", "empty", "normalization", "source"]
)
def test_only_published_admissible_days_supply_history(
    monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    from pyracast.local_time import local_day_bounds
    from pyracast.metering.models import EpiasCollectionJob
    from pyracast.method_forecasts.weather_history_eligibility import (
        MeterEvidenceWindow,
        batched_meter_evidence,
    )
    from tests.support.production_changes import provider
    from tests.support.provisional_measurements import DAY, acquisition

    system, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    link = provider(system, plant)
    options: dict[str, Any] = {}
    if invalid in ("available_at", "collected_at"):
        options[invalid] = NOW + timedelta(seconds=1)
    elif invalid == "empty":
        options["readings"] = []
    elif invalid == "normalization":
        options["normalization_policy"] = "unknown"
    snapshot = acquisition((configuration, link), complete=True, **options)
    if invalid == "source":
        EpiasCollectionJob.objects.filter(pk=snapshot.job_id).update(
            source_kind="settlement_injection"
        )
    start, end = local_day_bounds(DAY, configuration.timezone)
    window = MeterEvidenceWindow(
        configuration.pk, configuration.measurement_basis, DAY, DAY, start, end
    )
    evidence = batched_meter_evidence({plant.pk: window}, NOW, {plant.pk: plant})
    assert evidence[plant.pk].expected == frozenset()


@pytest.mark.parametrize("issued_before", [False, True])
def test_a_plant_back_below_the_minimum_record_says_so(
    monkeypatch: pytest.MonkeyPatch, issued_before: bool
) -> None:
    from pyracast.plants.models import MethodIssueOrigin
    from tests.support.retrospective import held_issue

    system, plant = neutral_plant(monkeypatch)
    now = NOW + timedelta(days=5)
    monkeypatch.setattr(timezone, "now", lambda: now)
    facts = enroll(system, plant, monkeypatch, at=NOW)
    client = Client()
    client.force_login(system.member)
    assert plant.current_configuration is not None
    ProductionObservation.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        measurement_basis="net_export",
        starts_at=now - timedelta(days=2),
        ends_at=now - timedelta(days=2, hours=-1),
        energy_mwh=2,
        quality="valid",
        source="manual",
        recorded_by=system.member,
        is_current=True,
    )
    today = now.date()
    if issued_before:
        # The last issued morning: three days before today, for that day and the two after it.
        morning = now - timedelta(days=3)
        for offset in range(3):
            held_issue(
                facts,
                day=morning.date() + timedelta(days=offset),
                slot=morning,
                issued_at=morning,
                origin=MethodIssueOrigin.LIVE,
            )
    slot = now - timedelta(minutes=10)
    for offset in range(3):
        MethodIssue.objects.create(
            plant=plant,
            capacity=capacity_of(plant),
            facts=facts,
            configuration=plant.current_configuration,
            version="open-blend-v7",
            slot_at=slot,
            issued_at=slot,
            reference_at=slot,
            target_date=today + timedelta(days=offset),
            cutoff_at=now + timedelta(hours=1),
            mode="paid",
            status="short_meter_history",
            diagnostics={
                "history_progress": {
                    "stage": "short_meter_history",
                    "member_meter_counts": [[5, 45]] * 4,
                }
            },
        )
    for day in (today, today + timedelta(days=1)):
        reasons = _forecast(client, plant, day)
        assert [(r["code"], r["progress"]) for r in reasons] == [
            (
                "gathering_history",
                {"basis": "measured", "meter_days": 5, "required_meter_days": 7},
            )
        ]


def test_latest_checks_windows_per_plant_and_respects_versions_in_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.method_forecasts.readiness import (
        ForecastWaitCode,
        _latest_checks,
        plants_notices,
    )
    from pyracast.plants.models import (
        IssueVersionReason,
        MethodIssueOrigin,
        MethodIssueVersion,
        PlantCapacity,
        PlantConfiguration,
        PlantMethodFacts,
    )
    from tests.support.method_issues import enrol_capacity

    now = NOW + timedelta(days=20)
    today = now.date()

    sys_a, plant_a = neutral_plant(monkeypatch, label="alpha")
    facts_a = enroll(sys_a, plant_a, monkeypatch, at=NOW)
    cap_a_orig = capacity_of(plant_a)
    cap_a_v1 = enrol_capacity(
        plant_a,
        sys_a.admin,
        now - timedelta(hours=4),
        rows=(Row(1, HISTORY_FROM, 72, 95, arrays=TRACKING_ARRAYS),),
    )
    cap_a_v2 = enrol_capacity(
        plant_a,
        sys_a.admin,
        now - timedelta(hours=3),
        rows=(Row(1, HISTORY_FROM, 74, 98, arrays=TRACKING_ARRAYS),),
    )
    assert len({cap_a_orig.pk, cap_a_v1.pk, cap_a_v2.pk}) == 3
    assert plant_a.current_configuration is not None
    # Create an old configuration at a moved location whose issue must be excluded.
    moved_cfg = PlantConfiguration.objects.create(
        plant=plant_a,
        region=plant_a.region,
        revision=plant_a.current_configuration.revision + 10,
        region_revision=plant_a.region.revision,
        latitude=plant_a.region.latitude + 1.0,
        longitude=plant_a.region.longitude,
        timezone=plant_a.region.timezone,
        measurement_basis=plant_a.current_configuration.measurement_basis,
        production_start=plant_a.current_configuration.production_start,
        created_by=sys_a.admin,
    )

    sys_b, plant_b = neutral_plant(monkeypatch, label="beta")
    facts_b = enroll(sys_b, plant_b, monkeypatch, at=NOW)
    cap_b = capacity_of(plant_b)
    assert plant_b.current_configuration is not None
    monkeypatch.setattr(timezone, "now", lambda: now)

    def add_issue(
        plant: Plant,
        facts: PlantMethodFacts,
        cap: PlantCapacity,
        cfg: PlantConfiguration,
        *,
        target_date: date,
        reference_at: datetime,
        slot_at: datetime,
        diagnostics: dict[str, Any],
    ) -> MethodIssue:
        return MethodIssue.objects.create(
            plant=plant,
            capacity=cap,
            facts=facts,
            configuration=cfg,
            version="open-blend-v7",
            origin=MethodIssueOrigin.LIVE,
            slot_at=slot_at,
            issued_at=slot_at,
            reference_at=reference_at,
            target_date=target_date,
            cutoff_at=slot_at + timedelta(hours=1),
            mode="paid",
            status="issued",
            payloads={},
            outage_scenarios={},
            steps={},
            diagnostics=diagnostics,
        )

    # Plant A: last day is today + 2; window covers [today, today + 2] (with a gap at today + 1).
    add_issue(
        plant_a,
        facts_a,
        cap_a_v2,
        plant_a.current_configuration,
        target_date=today - timedelta(days=1),
        reference_at=now - timedelta(days=2),
        slot_at=now - timedelta(days=2),
        diagnostics={"tag": "too-old-a"},
    )
    add_issue(
        plant_a,
        facts_a,
        cap_a_v2,
        moved_cfg,
        target_date=today + timedelta(days=5),
        reference_at=now - timedelta(hours=1),
        slot_at=now - timedelta(hours=1),
        diagnostics={"tag": "moved-location"},
    )
    add_issue(
        plant_a,
        facts_a,
        cap_a_v2,
        plant_a.current_configuration,
        target_date=today,
        reference_at=now - timedelta(hours=3),
        slot_at=now - timedelta(hours=1),
        diagnostics={"tag": "a-today-older-ref"},
    )
    a_today_win = add_issue(
        plant_a,
        facts_a,
        cap_a_orig,
        plant_a.current_configuration,
        target_date=today,
        reference_at=now - timedelta(hours=2),
        slot_at=now - timedelta(hours=2),
        diagnostics={"method": {"levels": {"icon_global": 1.45}}, "equipment_out": False},
    )
    a_last_win = add_issue(
        plant_a,
        facts_a,
        cap_a_v2,
        plant_a.current_configuration,
        target_date=today + timedelta(days=2),
        reference_at=now - timedelta(hours=2),
        slot_at=now - timedelta(hours=1),
        diagnostics={"method": {"levels": {"icon_global": 1.35}}, "equipment_out": False},
    )
    # Committed version with distinct capacity and empty diagnostics overrides a_today_win;
    # future version is ignored.
    MethodIssueVersion.objects.create(
        issue=a_today_win,
        plant=plant_a,
        capacity=cap_a_v1,
        version_number=1,
        call_fingerprint="1" * 64,
        day_fingerprint="2" * 64,
        reason=IssueVersionReason.CAPACITY_RECORD,
        calculated_at=now - timedelta(minutes=20),
        committed_at=now - timedelta(minutes=10),
        diagnostics={},
        payloads={},
        steps=[],
    )
    MethodIssueVersion.objects.create(
        issue=a_today_win,
        plant=plant_a,
        capacity=cap_a_v2,
        version_number=2,
        call_fingerprint="3" * 64,
        day_fingerprint="4" * 64,
        reason=IssueVersionReason.CAPACITY_RECORD,
        calculated_at=now + timedelta(minutes=5),
        committed_at=now + timedelta(minutes=10),
        diagnostics={"method": {"levels": {"icon_global": 1.9}}, "equipment_out": False},
        payloads={},
        steps=[],
    )

    # Plant B: last day is today - 8; window covers [today - 10, today - 8].
    add_issue(
        plant_b,
        facts_b,
        cap_b,
        plant_b.current_configuration,
        target_date=today - timedelta(days=11),
        reference_at=now - timedelta(days=12),
        slot_at=now - timedelta(days=12),
        diagnostics={"tag": "too-old-b"},
    )
    b_first = add_issue(
        plant_b,
        facts_b,
        cap_b,
        plant_b.current_configuration,
        target_date=today - timedelta(days=10),
        reference_at=now - timedelta(days=10),
        slot_at=now - timedelta(days=10),
        diagnostics={"tag": "b-first"},
    )
    add_issue(
        plant_b,
        facts_b,
        cap_b,
        plant_b.current_configuration,
        target_date=today - timedelta(days=8),
        reference_at=now - timedelta(days=9),
        slot_at=now - timedelta(days=9),
        diagnostics={"tag": "b-last-earlier-slot"},
    )
    b_last_win = add_issue(
        plant_b,
        facts_b,
        cap_b,
        plant_b.current_configuration,
        target_date=today - timedelta(days=8),
        reference_at=now - timedelta(days=9),
        slot_at=now - timedelta(days=8, hours=23),
        diagnostics={"tag": "b-last-win"},
    )

    with CaptureQueriesContext(connection) as queries:
        grouped = _latest_checks(now, [plant_a.pk, plant_b.pk])

    assert len(queries) == 1
    assert "OVER (PARTITION BY" in queries[0]["sql"]
    assert [row.pk for row in grouped[plant_a.pk]] == [a_today_win.pk, a_last_win.pk]
    assert [row.pk for row in grouped[plant_b.pk]] == [b_first.pk, b_last_win.pk]
    assert grouped[plant_a.pk][0].shown_capacity == cap_a_v1.pk
    assert grouped[plant_a.pk][0].shown_diagnostics == {}
    assert grouped[plant_b.pk][1].shown_diagnostics == {"tag": "b-last-win"}
    assert list(_latest_checks(now, [plant_a.pk])) == [plant_a.pk]

    notices_a = plants_notices([plant_a], now=now)[plant_a.pk]
    assert len(notices_a) == 1
    assert notices_a[0].code == ForecastWaitCode.PRODUCTION_ABOVE_POWER
    assert notices_a[0].mean_level == pytest.approx(1.35)

    # Tenant isolation on SitesView: readings succeed and each tenant sees only its own plant.
    client_a = Client()
    client_a.force_login(sys_a.member)
    resp_a = client_a.get(_sites(plant_a))
    assert resp_a.status_code == 200
    body_a = resp_a.json()["results"]
    assert [row["plant"]["id"] for row in body_a] == [plant_a.pk]
    assert body_a[0]["plant"]["readings_unavailable"] is False
    assert [r["code"] for r in body_a[0]["plant"]["parameters"]["forecast_reasons"]] == [
        "production_above_power"
    ]

    client_b = Client()
    client_b.force_login(sys_b.member)
    resp_b = client_b.get(_sites(plant_b))
    assert resp_b.status_code == 200
    body_b = resp_b.json()["results"]
    assert [row["plant"]["id"] for row in body_b] == [plant_b.pk]
    assert body_b[0]["plant"]["readings_unavailable"] is False
    assert body_b[0]["plant"]["parameters"]["forecast_reasons"] == []
