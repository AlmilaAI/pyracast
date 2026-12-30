from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.change_requests.operations import submit_production
from pyracast.incidents.models import IncidentKind, OutageEffect
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedules import production_plant_code
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import (
    Row,
    Values,
    assumed_array_for_mounting,
    capacity_rows,
    record_capacity,
    with_latest_capacity,
)
from pyracast.plants.display_units import (
    DisplayUnits,
    display_units_for,
    plant_display_units,
    plant_display_units_and_configuration,
)
from pyracast.plants.forecasting import configuration_payload
from pyracast.plants.models import (
    CapacityOrigin,
    LicenceKind,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    ObservationQuality,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
    SellerKind,
)
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ProductionChange
from pyracast.plants.regime import InitialRegime, with_latest_regime
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7
from pyracast.solar import Daylight
from tests.support.budgets import assert_scale_invariant, query_budget
from tests.support.domain import NOW, System, make_system
from tests.support.method_email import finished_morning
from tests.support.method_issues import capacity_of, enroll
from tests.support.notifications import LOCAL_MAIL, SLOT, attached_sheet, member_set
from tests.support.official_schedule import stored_snapshot
from tests.support.series_reads import HOUR, local_day

pytestmark = pytest.mark.django_db(transaction=True, databases="__all__")

ZONE = ZoneInfo(ISTANBUL_ZONE)


def _create_region_plant(
    tenant: Tenant,
    owner: User,
    *,
    index: int,
    name: str,
    dc_mw: float,
    licence_kind: str | None,
    production_start: date | None = None,
) -> tuple[Region, Plant]:
    region = submit_region(
        WorkspaceMember(owner),
        tenant.pk,
        name=f"Site {index} {name}",
        latitude=38.0 + index * 0.05,
        longitude=32.0 + index * 0.05,
    )
    regime = None
    if licence_kind == LicenceKind.LICENSED:
        regime = InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF)
    elif licence_kind == LicenceKind.UNLICENSED:
        regime = InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        )
    plant = create_plant(
        WorkspaceMember(owner),
        tenant.pk,
        region.pk,
        PlantParameters(
            production_start=production_start or date(2026, 1, 1),
            name=name,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
        Values(dc_mw, dc_mw, mounting_type="fixed"),
        regime=regime,
    )
    return region, plant


def _issue_for_day(
    facts: PlantMethodFacts,
    day: date,
    slot_at: datetime,
    hourly_mwh: dict[int, float],
    *,
    daylight_hours: tuple[int, int] = (9, 15),
) -> MethodIssue:
    start, end = local_day_bounds(day, ISTANBUL_ZONE)
    config = facts.plant.current_configuration
    assert config is not None
    cap = capacity_of(facts.plant)
    row = capacity_rows(cap)[0]
    power_steps = []
    steps_json = []
    cursor = start
    while cursor < end:
        nxt = cursor + HOUR
        local_hour = cursor.astimezone(ZONE).hour
        mwh = hourly_mwh.get(local_hour, 0.0)
        power_steps.append(PowerInterval(cursor, nxt, mwh))
        steps_json.append(
            {
                "start": cursor.isoformat(),
                "end": nxt.isoformat(),
                "power_mw": mwh,
                "energy_mwh": mwh,
            }
        )
        cursor = nxt
    dl_start = start + daylight_hours[0] * HOUR
    dl_end = start + daylight_hours[1] * HOUR
    daylight = Daylight(((dl_start, dl_end),), dl_start, dl_end, "normal")
    payload = {
        **forecast(
            tuple(power_steps),
            start=start,
            end=end,
            resolution_minutes=60,
            limit_mw=max(row.dc_capacity_mw, 100.0),
            daylight=daylight,
        ),
        "configuration": configuration_payload(config, row),
        "model_version": OPEN_BLEND_V7,
        "provenance": {
            "series": OPEN_BLEND_V7,
            "slot_at": slot_at.isoformat(),
            "issued_at": slot_at.isoformat(),
            "members": [],
        },
    }
    return MethodIssue.objects.create(
        plant=facts.plant,
        configuration=config,
        capacity=cap,
        facts=facts,
        target_date=day,
        slot_at=slot_at,
        reference_at=slot_at - timedelta(minutes=30),
        cutoff_at=start + 6 * HOUR,
        issued_at=slot_at,
        mode="paid",
        origin=MethodIssueOrigin.LIVE,
        version=OPEN_BLEND_V7,
        status=MethodIssueStatus.ISSUED,
        payloads={"60": payload},
        outage_scenarios={"60": None},
        steps=steps_json,
        inputs={"weather_ids": [], "target_runs": {}, "meter_snapshot_ids": []},
        diagnostics={},
    )


def _record_meter(plant: Plant, day: date, hourly_mwh: dict[int, float], actor: User) -> None:
    start, end = local_day_bounds(day, ISTANBUL_ZONE)
    config = plant.current_configuration
    assert config is not None
    rows = []
    cursor = start
    while cursor < end:
        nxt = cursor + HOUR
        local_hour = cursor.astimezone(ZONE).hour
        rows.append(
            ProductionObservation(
                plant=plant,
                configuration=config,
                code_run=config.code_run,
                measurement_basis=config.measurement_basis,
                starts_at=cursor,
                ends_at=nxt,
                energy_mwh=hourly_mwh.get(local_hour, 0.0),
                quality=ObservationQuality.VALID,
                recorded_by=actor,
                source="meter",
            )
        )
        cursor = nxt
    ProductionObservation.objects.bulk_create(rows)


def test_pinned_plant_configurations_and_auth_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    today = NOW.astimezone(ZONE).date()

    owner = User.objects.create_user("units-owner")
    viewer = User.objects.create_user("units-viewer")
    outsider = User.objects.create_user("units-outsider")
    tenant = Tenant.objects.create(name="Units Workspace")
    other_tenant = Tenant.objects.create(name="Other Workspace")
    Membership.objects.create(user=owner, tenant=tenant, role=WorkspaceRole.ADMIN)
    Membership.objects.create(user=viewer, tenant=tenant, role=WorkspaceRole.VIEWER)
    Membership.objects.create(user=outsider, tenant=other_tenant, role=WorkspaceRole.ADMIN)

    cases: list[tuple[str, float, str | None, dict[str, Any]]] = [
        (
            "Roof 30 kW",
            0.03,
            LicenceKind.UNLICENSED,
            {
                "regime": "unlicensed",
                "energy": "kWh",
                "power": "kW",
                "dc_power": "kWp",
                "ac_power": "kW AC",
                "scale": 1000,
                "summary_step": 0.1,
                "summary_decimals": 1,
                "hourly_step": 0.1,
                "hourly_decimals": 1,
            },
        ),
        (
            "Roof 800 kW",
            0.8,
            LicenceKind.UNLICENSED,
            {
                "regime": "unlicensed",
                "energy": "kWh",
                "power": "kW",
                "dc_power": "kWp",
                "ac_power": "kW AC",
                "scale": 1000,
                "summary_step": 1.0,
                "summary_decimals": 0,
                "hourly_step": 1.0,
                "hourly_decimals": 0,
            },
        ),
        (
            "Land 14 MW",
            14.0,
            LicenceKind.UNLICENSED,
            {
                "regime": "unlicensed",
                "energy": "kWh",
                "power": "kW",
                "dc_power": "kWp",
                "ac_power": "kW AC",
                "scale": 1000,
                "summary_step": 1.0,
                "summary_decimals": 0,
                "hourly_step": 1.0,
                "hourly_decimals": 0,
            },
        ),
        (
            "Small 1 MW",
            1.0,
            LicenceKind.LICENSED,
            {
                "regime": "licensed",
                "energy": "MWh",
                "power": "MW",
                "dc_power": "MWp",
                "ac_power": "MW AC",
                "scale": 1,
                "summary_step": 0.001,
                "summary_decimals": 3,
                "hourly_step": 0.001,
                "hourly_decimals": 3,
            },
        ),
        (
            "Utility 100 MW",
            100.0,
            LicenceKind.LICENSED,
            {
                "regime": "licensed",
                "energy": "MWh",
                "power": "MW",
                "dc_power": "MWp",
                "ac_power": "MW AC",
                "scale": 1,
                "summary_step": 0.01,
                "summary_decimals": 2,
                "hourly_step": 0.001,
                "hourly_decimals": 3,
            },
        ),
        (
            "Legacy 100 MW",
            100.0,
            None,
            {
                "regime": "not_recorded",
                "energy": "MWh",
                "power": "MW",
                "dc_power": "MWp",
                "ac_power": "MW AC",
                "scale": 1,
                "summary_step": 0.01,
                "summary_decimals": 2,
                "hourly_step": 0.001,
                "hourly_decimals": 3,
            },
        ),
        (
            "Legacy 800 kW",
            0.8,
            None,
            {
                "regime": "not_recorded",
                "energy": "MWh",
                "power": "MW",
                "dc_power": "MWp",
                "ac_power": "MW AC",
                "scale": 1,
                "summary_step": 0.001,
                "summary_decimals": 3,
                "hourly_step": 0.001,
                "hourly_decimals": 3,
            },
        ),
    ]

    expected_by_name: dict[str, dict[str, Any]] = {}
    regions_by_name: dict[str, Region] = {}
    for index, (name, dc_mw, licence_kind, expected) in enumerate(cases, start=1):
        region, _plant = _create_region_plant(
            tenant, owner, index=index, name=name, dc_mw=dc_mw, licence_kind=licence_kind
        )
        expected_by_name[name] = expected
        regions_by_name[name] = region

    # Plant with dated capacity rows: past 100 MW, today 0.8 MW (governs), future 14 MW.
    dated_region, dated_plant = _create_region_plant(
        tenant,
        owner,
        index=20,
        name="Dated Licensed",
        dc_mw=100.0,
        licence_kind=LicenceKind.LICENSED,
        production_start=today - timedelta(days=30),
    )
    fixed = (assumed_array_for_mounting("fixed"),)
    record_capacity(
        dated_plant,
        (
            Row(
                entry=1,
                first_day=today - timedelta(days=30),
                export_limit_mw=100.0,
                dc_capacity_mw=100.0,
                arrays=fixed,
            ),
            Row(
                entry=2,
                first_day=today,
                export_limit_mw=0.8,
                dc_capacity_mw=0.8,
                arrays=fixed,
            ),
            Row(
                entry=3,
                first_day=today + timedelta(days=10),
                export_limit_mw=14.0,
                dc_capacity_mw=14.0,
                arrays=fixed,
            ),
        ),
        actor=owner,
        origin=CapacityOrigin.WORKSPACE,
        revision=2,
        recorded_at=NOW,
    )
    expected_by_name["Dated Licensed"] = {
        "regime": "licensed",
        "energy": "MWh",
        "power": "MW",
        "dc_power": "MWp",
        "ac_power": "MW AC",
        "scale": 1,
        "summary_step": 0.001,
        "summary_decimals": 3,
        "hourly_step": 0.001,
        "hourly_decimals": 3,
    }
    regions_by_name["Dated Licensed"] = dated_region

    owner_client = Client()
    owner_client.force_login(owner)
    sites_response = owner_client.get(f"/api/tenants/{tenant.pk}/sites/")
    assert sites_response.status_code == 200
    by_name = {site["plant"]["name"]: site["plant"] for site in sites_response.json()["results"]}
    for name, expected in expected_by_name.items():
        assert by_name[name]["display_units"] == expected
        plants_response = owner_client.get(
            f"/api/tenants/{tenant.pk}/regions/{regions_by_name[name].pk}/plants/"
        )
        assert plants_response.status_code == 200
        [plant_json] = plants_response.json()["results"]
        assert plant_json["display_units"] == expected

    # Viewer receives identical display_units and no licence warnings.
    viewer_client = Client()
    viewer_client.force_login(viewer)
    viewer_sites = viewer_client.get(f"/api/tenants/{tenant.pk}/sites/")
    assert viewer_sites.status_code == 200
    viewer_by_name = {
        site["plant"]["name"]: site["plant"] for site in viewer_sites.json()["results"]
    }
    assert viewer_by_name["Roof 800 kW"]["display_units"] == expected_by_name["Roof 800 kW"]
    assert viewer_by_name["Roof 800 kW"]["regime"]["rows"][0]["warnings"] == []

    # Authorization boundaries: foreign workspace -> 403; foreign region under own workspace -> 404.
    outsider_client = Client()
    outsider_client.force_login(outsider)
    roof_region = regions_by_name["Roof 800 kW"]
    forbidden_sites = outsider_client.get(f"/api/tenants/{tenant.pk}/sites/")
    assert forbidden_sites.status_code == 403
    assert forbidden_sites.json()["code"] == "membership_required"
    assert "display_units" not in forbidden_sites.content.decode()

    forbidden_plants = outsider_client.get(
        f"/api/tenants/{tenant.pk}/regions/{roof_region.pk}/plants/"
    )
    assert forbidden_plants.status_code == 403
    assert forbidden_plants.json()["code"] == "membership_required"

    not_found_plants = outsider_client.get(
        f"/api/tenants/{other_tenant.pk}/regions/{roof_region.pk}/plants/"
    )
    assert not_found_plants.status_code == 404
    assert "display_units" not in not_found_plants.content.decode()


def test_sites_query_count_is_scale_invariant_and_regional_plants_has_no_extra_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    owner = User.objects.create_user("budget-owner")
    tenant = Tenant.objects.create(name="Budget Workspace")
    Membership.objects.create(user=owner, tenant=tenant, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(owner)

    created = 0
    first_region_id: list[int] = []
    specs = [
        (0.8, LicenceKind.UNLICENSED, "kWh"),
        (100.0, LicenceKind.LICENSED, "MWh"),
        (0.03, LicenceKind.UNLICENSED, "kWh"),
        (100.0, None, "MWh"),
    ]
    expected_energy: dict[str, str] = {}

    def seed(count: int) -> None:
        nonlocal created
        for _ in range(count):
            created += 1
            dc_mw, licence_kind, energy = specs[(created - 1) % len(specs)]
            name = f"Budget Plant {created}"
            region, _ = _create_region_plant(
                tenant, owner, index=created, name=name, dc_mw=dc_mw, licence_kind=licence_kind
            )
            if not first_region_id:
                first_region_id.append(region.pk)
            expected_energy[name] = energy

    def read_sites() -> None:
        response = client.get(f"/api/tenants/{tenant.pk}/sites/")
        assert response.status_code == 200
        payload = response.json()["results"]
        assert len(payload) == created
        for site in payload:
            plant = site["plant"]
            assert plant["display_units"]["energy"] == expected_energy[plant["name"]]

    assert_scale_invariant(seed, read_sites, small=2, large=12)

    # Single-plant regional endpoint stays within its baseline 12-statement query budget.
    url = f"/api/tenants/{tenant.pk}/regions/{first_region_id[0]}/plants/"
    client.get(url)
    with query_budget(12):
        response = client.get(url)
    assert response.status_code == 200
    [plant_json] = response.json()["results"]
    assert plant_json["display_units"]["energy"] == "kWh"


@pytest.mark.parametrize("language", ["en", "tr"])
def test_forecast_emails_and_workbooks_follow_plant_display_units(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, language: str
) -> None:
    settings.MAILERS = LOCAL_MAIL
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    today = SLOT.astimezone(ZONE).date()
    tomorrow = today + timedelta(days=1)

    cases = [
        (
            "Roof 800 kW",
            0.8,
            LicenceKind.UNLICENSED,
            3.4567,
            0.6424,
            "3,457" if language == "en" else "3.457",
            "kWh",
            "#,##0",
            "#,##0",
            3457.0,
            642.0,
            True,
        ),
        (
            "Roof 30 kW",
            0.03,
            LicenceKind.UNLICENSED,
            0.13684,
            0.02436,
            "136.8" if language == "en" else "136,8",
            "kWh",
            "#,##0.0",
            "#,##0.0",
            136.8,
            24.4,
            False,
        ),
        (
            "Licensed 1 MW",
            1.0,
            LicenceKind.LICENSED,
            4.5674,
            0.9123,
            "4.567" if language == "en" else "4,567",
            "MWh",
            "#,##0.000",
            "#,##0.000",
            4.567,
            0.912,
            False,
        ),
    ]

    for index, (
        name,
        dc_mw,
        licence_kind,
        day_total_mwh,
        peak_mwh,
        expected_mail_figure,
        expected_unit,
        expected_total_fmt,
        expected_hour_fmt,
        expected_total_cell,
        expected_hour_cell,
        add_outage,
    ) in enumerate(cases, start=1):
        mail.outbox.clear()
        system = make_system(approved=True, label=f"du-{language}-{index}")
        system.member.email = f"du-{language}-{index}@example.com"
        system.member.save()
        configure_reminders(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language=language,
            enabled=True,
            recipients=[system.member.email],
            now=NOW,
        )
        regime = (
            InitialRegime(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=False,
            )
            if licence_kind == LicenceKind.UNLICENSED
            else InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF)
        )
        plant = create_plant(
            WorkspaceMember(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=date(2026, 1, 1), name=name),
            Values(dc_mw, dc_mw, mounting_type="fixed"),
            regime=regime,
        )
        facts = enroll(
            system,
            plant,
            monkeypatch,
            at=NOW,
            rows=(
                Row(
                    entry=1,
                    first_day=date(2026, 1, 1),
                    export_limit_mw=dc_mw,
                    dc_capacity_mw=dc_mw,
                    arrays=(assumed_array_for_mounting("fixed"),),
                ),
            ),
        )
        rest_mwh = round(day_total_mwh - peak_mwh, 6)
        hourly = {10: peak_mwh, 11: rest_mwh}
        _issue_for_day(facts, today, SLOT - timedelta(hours=1), hourly)
        _issue_for_day(facts, tomorrow, SLOT - timedelta(hours=1), hourly)

        if add_outage:
            save_incident(
                WorkspaceMember(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                kind=IncidentKind.GRID,
                starts_at=NOW - HOUR,
                ends_at=None,
                effect=OutageEffect.PLANT_STOPPED,
                title="Maintenance",
                notes="",
                stations_out=[],
                available_dc_mw=None,
            )

        finished_morning(plant)
        enqueue_due(SLOT)
        delivery_id = NotificationDelivery.objects.get(
            schedule__region=system.region, scheduled_for=SLOT
        ).pk
        monkeypatch.setattr(timezone, "now", lambda: SLOT)
        assert process_notification(delivery_id, SLOT)
        monkeypatch.setattr(timezone, "now", lambda: NOW)

        delivery = NotificationDelivery.objects.get(pk=delivery_id)
        assert delivery.status == "sent"
        message = mail.outbox[-1]
        assert isinstance(message, EmailMultiAlternatives)
        ((html, _),) = message.alternatives
        assert isinstance(html, str)
        assert f"{expected_mail_figure} {expected_unit}" in message.body
        assert (
            f"{expected_mail_figure}&nbsp;" in html
            or f"{expected_mail_figure}\u00a0{expected_unit}" in html
        )

        sheet = attached_sheet(message)
        forecast_col = (
            f"Forecast ({expected_unit})" if language == "en" else f"Tahmin ({expected_unit})"
        )
        # One open-ended outage adds the 4-row dated return-hour picker block above Daily totals.
        hdr_row = 11 if add_outage else 7
        warning = (
            "The forecast could not be updated. Last update: 10 Nov 2026, 08:00"
            if language == "en"
            else "Tahmin güncellenemedi. Son güncelleme: 10 Kas\u0131m 2026, 08:00"
        )
        assert sheet[f"A{hdr_row - 1}"].value == warning
        assert sheet[f"C{hdr_row}"].value == forecast_col
        if add_outage:
            without_col = (
                f"If the outage ends ({expected_unit})"
                if language == "en"
                else f"Kesinti biterse ({expected_unit})"
            )
            assert sheet[f"D{hdr_row}"].value == without_col
            assert sheet[f"D{hdr_row + 1}"].value == pytest.approx(expected_total_cell)
            assert sheet[f"D{hdr_row + 1}"].number_format == expected_total_fmt
            assert sheet[f"D{hdr_row + 2}"].value == pytest.approx(expected_total_cell)
            assert sheet[f"D{hdr_row + 2}"].number_format == expected_total_fmt
            assert sheet[f"C{hdr_row + 1}"].value == 0
            assert sheet[f"C{hdr_row + 1}"].number_format == expected_total_fmt
        else:
            assert sheet[f"C{hdr_row + 1}"].value == pytest.approx(expected_total_cell)
            assert sheet[f"C{hdr_row + 1}"].number_format == expected_total_fmt

        # Find the first hourly row for 10:00 and check value and number format.
        check_col = 4 if add_outage else 3
        hourly_values: list[tuple[float, str]] = []
        for r in range(hdr_row + 3, sheet.max_row + 1):
            val = sheet.cell(r, check_col).value
            if isinstance(val, int | float) and val > 0:
                hourly_values.append((float(val), sheet.cell(r, check_col).number_format))
        assert any(
            abs(val - expected_hour_cell) < 1e-6 and fmt == expected_hour_fmt
            for val, fmt in hourly_values
        ), f"Expected {expected_hour_cell} with {expected_hour_fmt} in {hourly_values}"


def test_comparison_scoring_head_to_head_and_workbook_preserve_plant_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    day1 = local_day(-2)
    day2 = local_day(-1)

    # 800 kW unlicensed plant with sub-0.01 MWh differences and 2-day official plan comparison.
    sys800: System = make_system(approved=True, label="cmp800")
    plant800 = create_plant(
        WorkspaceMember(sys800.member),
        sys800.tenant.pk,
        sys800.region.pk,
        PlantParameters(
            production_start=date(2026, 1, 1),
            name="Roof 800 kW",
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
        Values(0.8, 0.8, mounting_type="fixed"),
        regime=InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        ),
    )
    facts800 = enroll(
        sys800,
        plant800,
        monkeypatch,
        at=NOW,
        rows=(
            Row(
                entry=1,
                first_day=date(2026, 1, 1),
                export_limit_mw=0.8,
                dc_capacity_mw=0.8,
                arrays=(assumed_array_for_mounting("fixed"),),
            ),
        ),
    )
    start1, _ = local_day_bounds(day1, ISTANBUL_ZONE)
    start2, _ = local_day_bounds(day2, ISTANBUL_ZONE)

    # Day 1: every daylight hour has 0.004 MWh (4 kWh) absolute error, with alternating signs so
    # daily total is 0.556 MWh actual vs 0.552 MWh forecast (-0.004 error) and hourly_mae = 0.004.
    day1_actual = {12: 0.456, **{h: 0.010 for h in (*range(7, 12), *range(13, 18))}}
    day1_forecast = {
        12: 0.452,
        **{h: 0.014 for h in range(7, 12)},
        **{h: 0.006 for h in range(13, 18)},
    }
    _issue_for_day(facts800, day1, start1 - 13 * HOUR, day1_forecast, daylight_hours=(7, 18))
    _record_meter(plant800, day1, day1_actual, sys800.member)
    _issue_for_day(facts800, day2, start2 - 13 * HOUR, {12: 0.454})
    _record_meter(plant800, day2, {12: 0.455}, sys800.member)

    mapping = OfficialScheduleMapping.objects.create(
        plant=plant800,
        starts_on=local_day(-30),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        plant_eic=production_plant_code(plant800.pk),
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping,
        organization_id=10,
        uevcb_id=20,
        uevcb_eic="40W000000000800X",
    )
    for idx, (day_d, day_start, noon_val) in enumerate(
        ((day1, start1, Decimal("0.560")), (day2, start2, Decimal("0.451"))), start=1
    ):
        snapshot = stored_snapshot(mapping, day_d, day_start - 12 * HOUR, digest=f"{idx}" * 64)
        OfficialScheduleHour.objects.bulk_create(
            OfficialScheduleHour(
                snapshot=snapshot,
                interval_start=day_start + h * HOUR,
                planned_mwh=noon_val if h == 12 else Decimal("0"),
            )
            for h in range(24)
        )

    client = Client()
    client.force_login(sys800.member)
    perf_url = (
        f"/api/tenants/{sys800.tenant.pk}/regions/{sys800.region.pk}"
        f"/plants/{plant800.pk}/performance/"
    )
    export_url = (
        f"/api/tenants/{sys800.tenant.pk}/regions/{sys800.region.pk}"
        f"/plants/{plant800.pk}/performance/export/"
    )

    # Single-day check: 800 kW unlicensed preserves sub-0.01 MWh (kWh) precision.
    single_resp = client.get(
        perf_url,
        {"start_date": day1.isoformat(), "end_date": day1.isoformat()},
    )
    assert single_resp.status_code == 200
    single_data = single_resp.json()
    assert single_data["display_units"]["energy"] == "kWh"
    assert single_data["display_units"]["scale"] == 1000
    assert single_data["display_units"]["summary_decimals"] == 0
    [d1] = single_data["days"]
    assert d1["forecast_error_total_mwh"] == 0.044
    assert d1["forecast_error_average_mwh"] == 0.004
    assert d1["plan_error_total_mwh"] == 0.204
    assert d1["plan_error_average_mwh"] == 0.019
    assert d1["lower_error"] == "forecast"
    noon_hour = next(
        h for h in d1["hours"] if datetime.fromisoformat(h["start"]).astimezone(ZONE).hour == 12
    )
    assert noon_hour["actual_energy_mwh"] == 0.456
    assert noon_hour["forecast_energy_mwh"] == 0.452
    assert noon_hour["forecast_error_mwh"] == -0.004

    # Two-day automatic head-to-head check: preserves sub-0.01 MWh precision across range.
    multi_resp = client.get(
        perf_url,
        {"start_date": day1.isoformat(), "end_date": day2.isoformat()},
    )
    assert multi_resp.status_code == 200
    multi_data = multi_resp.json()
    assert multi_data["forecast_error_total_mwh"] == 0.045
    assert multi_data["forecast_error_average_mwh"] == 0.002
    assert multi_data["plan_error_total_mwh"] == 0.208
    assert multi_data["plan_error_average_mwh"] == 0.009
    assert multi_data["lower_error"] == "forecast"

    # Export in EN & TR for 800 kW unlicensed.
    for lang, actual_h, err_h in (
        ("en", "Actual (kWh)", "Pyracast hourly error, total (kWh)"),
        ("tr", "Gerçekleşen (kWh)", "Pyracast saatlik hata, toplam (kWh)"),
    ):
        exp = client.get(
            export_url,
            {"start_date": day1.isoformat(), "end_date": day1.isoformat()},
            headers={"Accept-Language": lang},
        )
        assert exp.status_code == 200
        book = load_workbook(BytesIO(exp.content))
        daily_sheet, hours_sheet, _about_sheet = book.worksheets
        day_rows = list(daily_sheet.iter_rows(values_only=True))
        header_idx = next(
            idx for idx, row in enumerate(day_rows) if row and row[0] in ("Date", "Tarih")
        )
        day_headers = list(day_rows[header_idx])
        assert err_h in day_headers
        err_col = day_headers.index(err_h) + 1
        assert daily_sheet.cell(header_idx + 2, err_col).value == pytest.approx(44.0)
        assert daily_sheet.cell(header_idx + 2, err_col).number_format == "#,##0"
        hour_headers = [hours_sheet.cell(1, c).value for c in range(1, hours_sheet.max_column + 1)]
        assert actual_h in hour_headers
        actual_col = hour_headers.index(actual_h) + 1
        noon_row_idx = next(
            idx
            for idx, row in enumerate(hours_sheet.iter_rows(min_row=2, values_only=True), 2)
            if isinstance(row[1], datetime) and row[1].hour == 12
        )
        assert hours_sheet.cell(noon_row_idx, actual_col).value == pytest.approx(456.0)
        assert hours_sheet.cell(noon_row_idx, actual_col).number_format == "#,##0"

    # 30 kW unlicensed & 1 MW licensed precision checks.
    for label, dc_mw, licence_kind, actual_mwh, forecast_mwh, exp_unit, exp_fmt, exp_val in (
        ("cmp30", 0.03, LicenceKind.UNLICENSED, 0.0244, 0.0238, "kWh", "#,##0.0", 24.4),
        ("cmp1mw", 1.0, LicenceKind.LICENSED, 0.785, 0.781, "MWh", "#,##0.000", 0.785),
    ):
        sys_p = make_system(approved=True, label=label)
        reg_p = (
            InitialRegime(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=False,
            )
            if licence_kind == LicenceKind.UNLICENSED
            else InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF)
        )
        plant_p = create_plant(
            WorkspaceMember(sys_p.member),
            sys_p.tenant.pk,
            sys_p.region.pk,
            PlantParameters(
                production_start=date(2026, 1, 1),
                name=label,
                measurement_basis=MeasurementBasis.NET_EXPORT,
            ),
            Values(dc_mw, dc_mw, mounting_type="fixed"),
            regime=reg_p,
        )
        facts_p = enroll(
            sys_p,
            plant_p,
            monkeypatch,
            at=NOW,
            rows=(
                Row(
                    entry=1,
                    first_day=date(2026, 1, 1),
                    export_limit_mw=dc_mw,
                    dc_capacity_mw=dc_mw,
                    arrays=(assumed_array_for_mounting("fixed"),),
                ),
            ),
        )
        _issue_for_day(facts_p, day1, start1 - 13 * HOUR, {12: forecast_mwh})
        _record_meter(plant_p, day1, {12: actual_mwh}, sys_p.member)
        c_p = Client()
        c_p.force_login(sys_p.member)
        r_p = c_p.get(
            f"/api/tenants/{sys_p.tenant.pk}/regions/{sys_p.region.pk}/plants/{plant_p.pk}/performance/",
            {"start_date": day1.isoformat(), "end_date": day1.isoformat()},
        )
        assert r_p.status_code == 200
        d_p = r_p.json()
        assert d_p["display_units"]["energy"] == exp_unit
        noon_p = next(
            h
            for h in d_p["days"][0]["hours"]
            if datetime.fromisoformat(h["start"]).astimezone(ZONE).hour == 12
        )
        assert noon_p["actual_energy_mwh"] == actual_mwh
        assert noon_p["forecast_energy_mwh"] == forecast_mwh
        e_p = c_p.get(
            f"/api/tenants/{sys_p.tenant.pk}/regions/{sys_p.region.pk}/plants/{plant_p.pk}/performance/export/",
            {"start_date": day1.isoformat(), "end_date": day1.isoformat()},
            headers={"Accept-Language": "en"},
        )
        assert e_p.status_code == 200
        wb_p = load_workbook(BytesIO(e_p.content))
        sh_p = wb_p["Hours"]
        assert sh_p["D1"].value == f"Actual ({exp_unit})"
        noon_row_p = next(
            idx
            for idx, row in enumerate(sh_p.iter_rows(min_row=2, values_only=True), 2)
            if isinstance(row[1], datetime) and row[1].hour == 12
        )
        assert sh_p.cell(noon_row_p, 4).value == pytest.approx(exp_val)
        assert sh_p.cell(noon_row_p, 4).number_format == exp_fmt


def test_plant_days_and_change_request_detail_carry_display_units(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True, label="days-cr")
    viewer = User.objects.create_user("days-cr-viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)

    plant = create_plant(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            production_start=date(2026, 1, 1),
            name="Roof 800 kW",
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
        Values(0.8, 0.8, mounting_type="fixed"),
        regime=InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        ),
    )
    yesterday = local_day(-1)
    _record_meter(plant, yesterday, {12: 0.456}, system.member)

    client = Client()
    client.force_login(system.member)
    days_resp = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/days/"
    )
    assert days_resp.status_code == 200
    days_json = days_resp.json()
    assert days_json["display_units"] == {
        "regime": "unlicensed",
        "energy": "kWh",
        "power": "kW",
        "dc_power": "kWp",
        "ac_power": "kW AC",
        "scale": 1000,
        "summary_step": 1.0,
        "summary_decimals": 0,
        "hourly_step": 1.0,
        "hourly_decimals": 0,
    }
    prod_day = next(day for day in days_json["production"] if day["date"] == yesterday.isoformat())
    assert prod_day["total_mwh"] == pytest.approx(0.456)

    start_y, _ = local_day_bounds(yesterday, ISTANBUL_ZONE)
    obs = ProductionObservation.objects.get(plant=plant, starts_at=start_y + 12 * HOUR)
    assert plant.current_configuration_id is not None
    request_row = submit_production(
        WorkspaceMember(viewer),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        changes=[
            ProductionChange(
                starts_at=start_y + 12 * HOUR,
                ends_at=start_y + 13 * HOUR,
                expected_revision_id=obs.pk,
                action="set",
                energy=Decimal("500.0"),
                quality=ObservationQuality.VALID,
            )
        ],
        unit="kWh",
        reason="Meter check",
        idempotency_key=UUID("00000000-0000-0000-0000-000000000800"),
    )
    cr_resp = client.get(f"/api/tenants/{system.tenant.pk}/change-requests/{request_row.pk}/")
    assert cr_resp.status_code == 200
    cr_json = cr_resp.json()
    assert cr_json["display_units"]["energy"] == "kWh"
    assert cr_json["display_units"]["scale"] == 1000
    assert cr_json["production_items"][0]["energy_mwh"] == pytest.approx(0.5)


def test_display_units_for_covers_micro_plant_and_payload_round_trip() -> None:
    micro = display_units_for(0.005, LicenceKind.UNLICENSED)
    assert micro.as_dict() == {
        "regime": "unlicensed",
        "energy": "kWh",
        "power": "kW",
        "dc_power": "kWp",
        "ac_power": "kW AC",
        "scale": 1000,
        "summary_step": 0.01,
        "summary_decimals": 2,
        "hourly_step": 0.01,
        "hourly_decimals": 2,
    }
    assert micro.summary_quantum_mwh == Decimal("0.00001")
    assert micro.excel_summary_format == "#,##0.00"
    assert micro.excel_hourly_format == "#,##0.00"
    assert DisplayUnits.from_payload(micro) is micro
    assert DisplayUnits.from_payload(micro.as_dict()) == micro
    assert DisplayUnits.from_payload(None) == display_units_for(None, None)


def test_plain_plant_loads_export_units_and_current_configuration_in_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    plant = create_plant(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=local_day(-10), name="Roof 30 kW"),
        Values(0.03, 0.03, mounting_type="fixed"),
        regime=InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        ),
    )
    plain = Plant.objects.get(pk=plant.pk)
    with CaptureQueriesContext(connection) as queries:
        units, configuration = plant_display_units_and_configuration(
            plain, today=local_day(0), configuration=None
        )
    assert len(queries) == 1
    assert configuration is not None
    assert configuration.pk == plant.current_configuration_id
    assert (units.energy, units.summary_step, units.hourly_step) == ("kWh", 0.1, 0.1)


def test_plant_display_units_without_capacity_or_annotations_uses_single_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    bare_plant = Plant.objects.create(region=system.region, name="Bare Plant")

    annotated = with_latest_regime(
        with_latest_capacity(Plant.objects.select_related("region"))
    ).get(pk=bare_plant.pk)
    with CaptureQueriesContext(connection) as annotated_queries:
        units = plant_display_units(annotated)
    assert len(annotated_queries) == 0
    assert units == display_units_for(None, None)

    plain = Plant.objects.select_related("region").get(pk=bare_plant.pk)
    with CaptureQueriesContext(connection) as plain_queries:
        units_plain = plant_display_units(plain)
    assert len(plain_queries) == 1
    assert units_plain == display_units_for(None, None)


@pytest.mark.parametrize("language", ["en", "tr"])
def test_unlicensed_outage_and_capacity_validation_errors_use_plant_units(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    plant = create_plant(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            production_start=date(2026, 1, 1),
            name="Roof 800 kW",
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
        Values(0.8, 0.8, mounting_type="fixed"),
        regime=InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        ),
    )
    client = Client()
    client.force_login(system.member)
    today = local_day(0)
    starts_at = local_day_bounds(today, ISTANBUL_ZONE)[0].isoformat()
    outages_path = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    )
    capacity_path = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/"
    )
    headers = {"Accept-Language": language}

    exceeded = client.post(
        outages_path,
        {
            "kind": "panels",
            "title": "Inverter check",
            "notes": "",
            "starts_at": starts_at,
            "ends_at": None,
            "effect": "reduced_capacity",
            "available_dc_mw": 0.8,
        },
        content_type="application/json",
        headers=headers,
    )
    assert exceeded.status_code == 400
    expected_exceeded = (
        "Enter less than the panel capacity of 800 kWp."
        if language == "en"
        else "800 kWp panel gücünden az bir değer girin."
    )
    assert exceeded.json()["fields"]["available_dc_mw"] == expected_exceeded
    assert "MWp" not in exceeded.json()["message"]

    created = client.post(
        outages_path,
        {
            "kind": "panels",
            "title": "Partial outage",
            "notes": "",
            "starts_at": starts_at,
            "ends_at": None,
            "effect": "reduced_capacity",
            "available_dc_mw": 0.6,
        },
        content_type="application/json",
        headers=headers,
    )
    assert created.status_code == 201

    too_small = client.post(
        capacity_path,
        {
            "revision": 1,
            "operation": "correct",
            "entry": 1,
            "first_day": "2026-01-01",
            "dc_capacity_mw": 0.5,
            "export_limit_mw": 0.5,
            "inverter_station_count": None,
        },
        content_type="application/json",
        headers=headers,
    )
    assert too_small.status_code == 400
    field_error = too_small.json()["fields"]["dc_capacity_mw"]
    assert "600 kWp" in field_error
    assert "MWp" not in field_error


def test_round_energy_helpers_match_half_away_from_zero_and_normalize_negative_zero() -> None:
    from math import copysign, nextafter

    from pyracast.plants.display_units import round_energy_decimal

    mwh = display_units_for(12.0, LicenceKind.LICENSED)
    kwh_5kw = display_units_for(0.005, LicenceKind.UNLICENSED)
    kwh_800kw = display_units_for(0.8, LicenceKind.UNLICENSED)

    assert mwh.hourly_quantum_mwh == Decimal("0.001")
    assert kwh_5kw.hourly_quantum_mwh == Decimal("0.00001")
    assert kwh_800kw.hourly_quantum_mwh == Decimal("0.001")

    assert round_energy_decimal(24.125, decimals=2) == Decimal("24.13")
    assert round_energy_decimal(nextafter(24.125, 0), decimals=2) == Decimal("24.12")
    assert round_energy_decimal(0.0010049999999999998, scale=1000, decimals=2) == Decimal("1.00")
    assert round_energy_decimal(0.001005, scale=1000, decimals=2) == Decimal("1.01")
    assert round_energy_decimal(Decimal("3.6475"), scale=1000, decimals=0) == Decimal("3648")
    assert round_energy_decimal(0.0, decimals=2) == Decimal("0.00")

    neg_zero_dec = round_energy_decimal(-0.0001, decimals=2)
    assert neg_zero_dec == Decimal("0.00")
    assert not neg_zero_dec.is_signed()

    assert mwh.round_summary(None) is None
    assert mwh.round_hourly(None) is None
    assert mwh.round_summary(24.125) == 24.13
    assert mwh.round_summary(nextafter(24.125, 0)) == 24.12
    assert kwh_5kw.round_hourly(0.0010049999999999998) == 1.0
    assert kwh_800kw.round_hourly(3.6470474999999998) == 3647.0

    neg_summary = mwh.round_summary(-0.0001)
    assert neg_summary == 0.0
    assert copysign(1.0, neg_summary) == 1.0

    neg_hourly = mwh.round_hourly(-0.0001)
    assert neg_hourly == 0.0
    assert copysign(1.0, neg_hourly) == 1.0
    kwh_30kw = display_units_for(0.03, LicenceKind.UNLICENSED)
    assert not mwh.fits_hourly_step(Decimal("NaN"))
    assert not mwh.fits_hourly_step(Decimal("Infinity"))
    assert mwh.fits_hourly_step(Decimal("0"))
    assert mwh.fits_hourly_step(Decimal("-0.0"))
    assert mwh.fits_hourly_step(Decimal("1.234"))
    assert mwh.fits_hourly_step(Decimal("1.234000"))
    assert not mwh.fits_hourly_step(Decimal("1.2345"))
    assert not mwh.fits_hourly_step(Decimal("1.2340004"))
    assert kwh_800kw.fits_hourly_step(Decimal("0.123"))
    assert kwh_800kw.fits_hourly_step(Decimal("0.1230"))
    assert not kwh_800kw.fits_hourly_step(Decimal("0.1234"))
    assert kwh_30kw.fits_hourly_step(Decimal("0.0244"))
    assert not kwh_30kw.fits_hourly_step(Decimal("0.02445"))
    assert not kwh_30kw.fits_hourly_step(Decimal("1.2340004"))
    assert kwh_5kw.fits_hourly_step(Decimal("0.00001"))
    assert not kwh_5kw.fits_hourly_step(Decimal("0.000001"))
