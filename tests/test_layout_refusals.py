from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from html import escape

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.accounts.models import UserLanguagePreference
from pyracast.forecasts.models import CollectionJob, DispatcherPhase
from pyracast.method_forecasts.models import (
    MethodSlotJob,
    SlotStatus,
    UnitOutcome,
    UnitStatus,
)
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import record_dispatch_phase
from pyracast.plants.capacity import (
    CapacityArray,
    OtherGenerationSpec,
    Row,
    StorageSpec,
    record_capacity,
)
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MeasurementBasis,
    MethodIssue,
    MethodIssueStatus,
    MountKind,
    PlantConfiguration,
    PlantMethodFacts,
    StorageCoupling,
    ThermalClass,
)
from tests.support.api import verified_admin
from tests.support.delivery_health import answering_broker, recent_forecast
from tests.support.domain import System
from tests.support.method_issues import (
    HISTORY_FROM,
    TRACKING_ARRAYS,
    capacity_of,
    enroll,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)

REFERENCE = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
DUE = REFERENCE + timedelta(minutes=20)
RETRO_DAY = date(2026, 11, 24)


def _healthy_at(system: System, at: datetime) -> None:
    recent_forecast(system, at)
    for phase in DispatcherPhase.values:
        record_dispatch_phase(phase, at)


def _declared_fixed(
    *,
    tilt: float = 15.0,
    azimuth: float = 180.0,
    provenance: dict[str, str] | None = None,
) -> CapacityArray:
    return CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=tilt,
        azimuth=azimuth,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
        provenance=provenance or {},
    )


REFUSAL_CASES = [
    (
        "dual_axis",
        MeasurementBasis.NET_EXPORT,
        Row(
            1,
            HISTORY_FROM,
            70.0,
            90.0,
            arrays=(
                CapacityArray(
                    dc_share=Decimal("1.000000"),
                    placement=ArrayPlacement.GROUND,
                    mount=MountKind.DUAL_AXIS,
                    gamma_pdc=-0.0035,
                    thermal_class=ThermalClass.FREESTANDING,
                ),
            ),
        ),
        "unsupported_mounting",
        "Dual-axis tracker is not modelled yet.",
        "Çift eksenli takip henüz modellenmiyor.",
    ),
    (
        "other_mount",
        MeasurementBasis.NET_EXPORT,
        Row(
            1,
            HISTORY_FROM,
            70.0,
            90.0,
            arrays=(
                CapacityArray(
                    dc_share=Decimal("1.000000"),
                    placement=ArrayPlacement.GROUND,
                    mount=MountKind.OTHER,
                    other_description="Vertical bifacial fence",
                    gamma_pdc=-0.0035,
                    thermal_class=ThermalClass.FREESTANDING,
                ),
            ),
        ),
        "unsupported_mounting",
        "Mount not modelled: Vertical bifacial fence",
        "Modellenmeyen montaj: Vertical bifacial fence",
    ),
    (
        "fixed_assumed_azimuth",
        MeasurementBasis.NET_EXPORT,
        Row(
            1,
            HISTORY_FROM,
            70.0,
            90.0,
            arrays=(_declared_fixed(provenance={"azimuth": "assumed"}),),
        ),
        "undeclared_array_direction",
        "Fixed array direction is assumed. Declare the direction the panels face.",
        "Sabit dizi yönü varsay\u0131lan. Panellerin bakt\u0131ğ\u0131 yönü beyan edin.",
    ),
    (
        "net_export_zero_limit",
        MeasurementBasis.NET_EXPORT,
        Row(1, HISTORY_FROM, 0.0, 90.0, arrays=TRACKING_ARRAYS),
        "unsupported_export_limit",
        "Export limit is zero.",
        "Şebekeye veriş s\u0131n\u0131r\u0131 s\u0131f\u0131r.",
    ),
    (
        "net_export_unknown_limit",
        MeasurementBasis.NET_EXPORT,
        Row(1, HISTORY_FROM, None, 90.0, arrays=TRACKING_ARRAYS),
        "unsupported_export_limit",
        "Export limit is not known.",
        "Şebekeye veriş s\u0131n\u0131r\u0131 bilinmiyor.",
    ),
    (
        "ac_generation_limit_below_ac",
        MeasurementBasis.AC_GENERATION,
        Row(1, HISTORY_FROM, 60.0, 90.0, inverter_capacity_mw=80.0, arrays=TRACKING_ARRAYS),
        "unsupported_export_limit",
        "Export limit is below declared inverter capacity.",
        "Şebekeye veriş s\u0131n\u0131r\u0131 beyan edilen inverter gücünün alt\u0131nda.",
    ),
    (
        "ac_generation_zero_limit",
        MeasurementBasis.AC_GENERATION,
        Row(1, HISTORY_FROM, 0.0, 90.0, inverter_capacity_mw=80.0, arrays=TRACKING_ARRAYS),
        "unsupported_export_limit",
        "Export limit is zero.",
        "Şebekeye veriş s\u0131n\u0131r\u0131 s\u0131f\u0131r.",
    ),
    (
        "ac_generation_missing_ac",
        MeasurementBasis.AC_GENERATION,
        Row(1, HISTORY_FROM, 100.0, 90.0, inverter_capacity_mw=None, arrays=TRACKING_ARRAYS),
        "missing_inverter_capacity",
        "Inverter capacity is not known for this inverter-output meter.",
        "Bu inverter ç\u0131k\u0131ş\u0131 ölçümü için inverter gücü bilinmiyor.",
    ),
    (
        "net_export_ac_storage",
        MeasurementBasis.NET_EXPORT,
        Row(
            1,
            HISTORY_FROM,
            70.0,
            90.0,
            arrays=TRACKING_ARRAYS,
            storage=StorageSpec(present=True, coupling=StorageCoupling.AC),
        ),
        "unsupported_site_equipment",
        "Storage is behind the measured meter.",
        "Ölçülen sayac\u0131n arkas\u0131nda depolama bulunuyor.",
    ),
    (
        "ac_generation_dc_storage",
        MeasurementBasis.AC_GENERATION,
        Row(
            1,
            HISTORY_FROM,
            100.0,
            90.0,
            inverter_capacity_mw=80.0,
            arrays=TRACKING_ARRAYS,
            storage=StorageSpec(present=True, coupling=StorageCoupling.DC),
        ),
        "unsupported_site_equipment",
        "Storage is behind the measured meter.",
        "Ölçülen sayac\u0131n arkas\u0131nda depolama bulunuyor.",
    ),
    (
        "ac_generation_unknown_coupling_storage",
        MeasurementBasis.AC_GENERATION,
        Row(
            1,
            HISTORY_FROM,
            100.0,
            90.0,
            inverter_capacity_mw=80.0,
            arrays=TRACKING_ARRAYS,
            storage=StorageSpec(present=True, coupling=None),
        ),
        "unsupported_site_equipment",
        "Storage is behind the measured meter.",
        "Ölçülen sayac\u0131n arkas\u0131nda depolama bulunuyor.",
    ),
    (
        "net_export_other_generation",
        MeasurementBasis.NET_EXPORT,
        Row(
            1,
            HISTORY_FROM,
            70.0,
            90.0,
            arrays=TRACKING_ARRAYS,
            other_generation=OtherGenerationSpec(present=True, kind="wind"),
        ),
        "unsupported_site_equipment",
        "Other generation shares the net-export meter.",
        "Şebekeye veriş sayac\u0131n\u0131 paylaşan başka üretim bulunuyor.",
    ),
]


@pytest.mark.parametrize(
    ("case_id", "basis", "refused_row", "expected_status", "reason_en", "reason_tr"),
    REFUSAL_CASES,
    ids=[case[0] for case in REFUSAL_CASES],
)
def test_every_ruling_3_refusal_stops_before_compute_and_lists_with_reason(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    case_id: str,
    basis: str,
    refused_row: Row,
    expected_status: str,
    reason_en: str,
    reason_tr: str,
) -> None:
    recorded_access(monkeypatch, settings)
    received = weather_transport(monkeypatch)

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + timedelta(seconds=5))
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    retro = start_retrospective(
        system.admin,
        system.region.pk,
        RETRO_DAY,
        RETRO_DAY,
        ("08:40",),
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=REFERENCE,
    )
    unit = retro.units.get()

    from pyracast.method_forecasts.models import RetrospectiveRequest

    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        measurement_basis=basis
    )
    refused_cap = record_capacity(
        plant,
        (refused_row,),
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - timedelta(hours=1),
        revision=capacity_of(plant).revision + 1,
    )
    RetrospectiveRequest.objects.filter(pk=retro.pk).update(capacity=refused_cap)

    job = pending_slot(plant, REFERENCE)
    deliver_method_issue(job.pk)
    job.refresh_from_db()

    assert received == []
    assert job.status == SlotStatus.FAILED
    assert job.last_error == expected_status
    assert job.attempts == 0

    morning_rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE))
    assert len(morning_rows) == 3
    assert all(row.status == expected_status for row in morning_rows)

    # Deliver retrospective outside the live morning priority window.
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + timedelta(hours=4))
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert received == []
    assert unit.status == UnitStatus.DONE
    assert unit.outcome == UnitOutcome.NOT_COMPUTED
    assert unit.reason == expected_status

    monkeypatch.setattr(timezone, "now", lambda: DUE)
    _healthy_at(system, DUE)
    answering_broker(monkeypatch)
    report = delivery_health(DUE)
    assert report.counts["failed_method_jobs"] == 0
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1
    assert "plants_not_forecast_yet" not in report.alarms
    assert report.healthy is True

    from django.test import Client

    member = Client()
    member.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}"
    reasons = member.get(f"{base}/sites/").json()["results"][0]["plant"]["parameters"][
        "forecast_reasons"
    ]
    forecast = member.get(
        f"{base}/regions/{system.region.pk}/plants/{plant.pk}/forecast/",
        {"date": DUE.date().isoformat()},
    )
    assert forecast.json()["forecast_reasons"] == reasons
    (layout,) = [r for r in reasons if r["first_day"]]
    assert layout["first_day"] == HISTORY_FROM.isoformat()
    assert layout["code"] == {
        "net_export_zero_limit": "export_limit_zero",
        "net_export_unknown_limit": "export_limit_not_known",
        "ac_generation_zero_limit": "export_limit_zero",
        "ac_generation_limit_below_ac": "export_limit_below_inverter_capacity",
    }.get(case_id, expected_status)
    assert received == []
    client, admin = verified_admin()
    for language, expected_reason in (("en", reason_en), ("tr", reason_tr)):
        UserLanguagePreference.objects.update_or_create(user=admin, defaults={"language": language})
        response = client.get("/admin/plants/", {"issue": "plants_not_forecast_yet"})
        assert response.status_code == 200
        html = response.content.decode()
        assert plant.name in html
        prefix = (
            "From 1 November 2025: "
            if language == "en"
            else "1 Kas\u0131m 2025 tarihinden itibaren: "
        )
        assert escape(prefix + expected_reason) in html
        assert (
            escape(prefix + expected_reason)
            in client.get(f"/admin/plants/{system.region.pk}/").content.decode()
        )


def test_served_controls_and_actionable_failures_keep_alarming(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.plants.layout import layout_refusal

    # Served controls: none refused.
    assert (
        layout_refusal(
            (
                Row(
                    1,
                    HISTORY_FROM,
                    70.0,
                    90.0,
                    arrays=(
                        _declared_fixed(
                            provenance={
                                "tilt": "assumed",
                                "gamma_pdc": "assumed",
                                "thermal_class": "assumed",
                            }
                        ),
                    ),
                ),
            ),
            MeasurementBasis.NET_EXPORT,
        )
        is None
    )
    assert (
        layout_refusal(
            (
                Row(
                    1,
                    HISTORY_FROM,
                    80.0,
                    90.0,
                    inverter_capacity_mw=80.0,
                    arrays=TRACKING_ARRAYS,
                    storage=StorageSpec(present=True, coupling=StorageCoupling.AC),
                    other_generation=OtherGenerationSpec(present=True, kind="wind"),
                ),
            ),
            MeasurementBasis.AC_GENERATION,
        )
        is None
    )
    assert (
        layout_refusal(
            (
                Row(
                    1,
                    HISTORY_FROM,
                    None,
                    90.0,
                    inverter_capacity_mw=80.0,
                    arrays=TRACKING_ARRAYS,
                    storage=StorageSpec(present=None),
                    other_generation=OtherGenerationSpec(present=None),
                ),
            ),
            MeasurementBasis.AC_GENERATION,
        )
        is None
    )
    assert (
        layout_refusal(
            (
                Row(
                    1,
                    HISTORY_FROM,
                    70.0,
                    90.0,
                    arrays=TRACKING_ARRAYS,
                    storage=StorageSpec(present=None),
                    other_generation=OtherGenerationSpec(present=None),
                ),
            ),
            MeasurementBasis.NET_EXPORT,
        )
        is None
    )

    # Actionable failures (FACTS_INCOMPLETE, NO_CONFIGURATION) keep alarming.
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch)
    for fault in (MethodIssueStatus.FACTS_INCOMPLETE, MethodIssueStatus.NO_CONFIGURATION):
        MethodSlotJob.objects.all().delete()
        MethodIssue.objects.all().delete()
        system, plant = neutral_plant(monkeypatch, label=fault)
        facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
        monkeypatch.setattr(timezone, "now", lambda: REFERENCE + timedelta(seconds=5))
        if fault == MethodIssueStatus.FACTS_INCOMPLETE:
            PlantMethodFacts.objects.filter(pk=facts.pk).delete()
            PlantMethodFacts.objects.create(
                plant=plant,
                revision=facts.revision + 1,
                altitude_m=facts.altitude_m,
                latitude=37.0,
                longitude=31.0,
                history_from=facts.history_from,
                recorded_at=REFERENCE - timedelta(days=3),
                actor=system.admin,
                reason="Stale weather grid cell",
            )
        else:
            PlantConfiguration.objects.filter(plant=plant).update(
                created_at=REFERENCE + timedelta(days=1)
            )
            plant.current_configuration = None
            plant.save(update_fields=("current_configuration",))
        job = pending_slot(plant, REFERENCE)
        deliver_method_issue(job.pk)
        job.refresh_from_db()
        assert job.status == SlotStatus.FAILED
        assert job.last_error == fault

        monkeypatch.setattr(timezone, "now", lambda: DUE)
        _healthy_at(system, DUE)
        answering_broker(monkeypatch)
        report = delivery_health(DUE)
        assert report.counts["failed_method_jobs"] == 1
        assert report.counts["plants_not_forecast_yet"] == (
            1 if fault == MethodIssueStatus.FACTS_INCOMPLETE else 0
        )
        assert "failed_method_jobs" in report.alarms
        assert report.healthy is False
        # Clean up this plant so the second loop iteration sees only its own fault.
        system.region.deleted_at = DUE
        system.region.save(update_fields=("deleted_at",))


def test_dated_layouts_and_refusal_edge_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.forecast_method.contract import PlantFacts, Site
    from pyracast.method_forecasts.inputs import WeatherSite, _plant_in_service
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.layout import (
        dated_layouts,
        dated_layouts_if_computable,
        layout_refusal,
        method_serves_plant,
        plant_layout_refusal,
    )
    from pyracast.plants.models import PlantCapacity, PlantCapacityArray, PlantCapacityRow

    with pytest.raises(ValueError, match="at least one capacity row"):
        dated_layouts(())
    assert dated_layouts_if_computable(()) == ()

    incomplete_arrays = (
        CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=None,
            azimuth=180.0,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.SEMI_INTEGRATED,
        ),
        CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.GROUND,
            mount=MountKind.SINGLE_AXIS,
            axis_azimuth=180.0,
            gcr=None,
            max_angle=55.0,
            backtrack=True,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.FREESTANDING,
        ),
        CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=15.0,
            azimuth=180.0,
            gamma_pdc=None,
            thermal_class=ThermalClass.SEMI_INTEGRATED,
        ),
        CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=15.0,
            azimuth=180.0,
            gamma_pdc=-0.0035,
            thermal_class=None,
        ),
    )
    for bad_array in incomplete_arrays:
        with pytest.raises(ValueError, match="requires"):
            dated_layouts((Row(1, HISTORY_FROM, 50.0, 60.0, arrays=(bad_array,)),))

    bad_net_row = Row(1, HISTORY_FROM, 50.0, 60.0, inverter_capacity_mw=0.0, arrays=TRACKING_ARRAYS)
    assert (
        layout_refusal((bad_net_row,), MeasurementBasis.NET_EXPORT)
        == MethodIssueStatus.FACTS_INCOMPLETE
    )

    undescribed_other = Row(
        1,
        HISTORY_FROM,
        50.0,
        60.0,
        arrays=(
            CapacityArray(
                dc_share=Decimal("1.000000"),
                placement=ArrayPlacement.GROUND,
                mount=MountKind.OTHER,
                other_description="",
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.FREESTANDING,
            ),
        ),
    )
    from pyracast.method_forecasts.readiness import PlantReadinessInput, forecast_reasons_for_state
    from pyracast.platform_admin.read_models import console_reason_texts

    reasons = forecast_reasons_for_state(
        PlantReadinessInput(
            timezone_name="Europe/Istanbul",
            rows=(undescribed_other,),
            measurement_basis=MeasurementBasis.NET_EXPORT,
            has_meter_evidence=True,
        )
    )
    assert console_reason_texts(reasons[0]) == (
        "From 1 November 2025: Mounting type not supported.",
    )

    system, plant = neutral_plant(monkeypatch, label="no-cap-edge")
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - timedelta(days=4))
    cap = capacity_of(plant)
    site_without_basis = WeatherSite(
        PlantFacts(Site(39.0, 35.0, 1000), "Europe/Istanbul", (), ()),
        facts,
        cap,
        REFERENCE,
        Mode.PAID,
        None,
    )
    with pytest.raises(ValueError, match="measurement basis"):
        _plant_in_service(site_without_basis, ())

    PlantCapacityArray.objects.filter(row__capacity__plant=plant).delete()
    from pyracast.method_forecasts.readiness import plant_forecast_reasons

    PlantCapacityRow.objects.filter(capacity__plant=plant).delete()
    assert plant_forecast_reasons(plant, now=REFERENCE) == ()
    PlantCapacity.objects.filter(plant=plant).delete()
    assert plant_forecast_reasons(plant, now=REFERENCE) == ()
    assert method_serves_plant(plant) is False
    assert plant_layout_refusal(plant) is None
