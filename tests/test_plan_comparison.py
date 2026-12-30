import json
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from math import isfinite
from typing import NoReturn
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from dramatiq.brokers.stub import StubBroker
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, Tenant
from pyracast.background.clock import Clock
from pyracast.epias import (
    EpiasClient,
    EpiasPlant,
    EpiasPmsPlant,
    EpiasScheduleUnit,
    OfficialKgupDay,
    OfficialKgupHour,
)
from pyracast.metering.models import (
    EpiasJobStatus,
    MeterRequirement,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleUnit,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedules import (
    collect_official_schedule,
    discover_official_schedule_mapping,
    official_schedule_hours,
    production_plant_code,
)
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import (
    OFFICIAL_SCHEDULE,
    OFFICIAL_SCHEDULE_DISCOVERY,
    register_actors,
)
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.forecast_selection import ForecastOption
from pyracast.plants.models import MeasurementBasis, MethodIssueVersion, ProductionObservation
from pyracast.plants.performance import plant_production_comparison
from pyracast.plants.plan_comparison import (
    lower_error_hour,
    lower_error_summary,
    match_plan_to_forecast,
    rounded_decimal,
    shown_difference,
)
from pyracast.plants.plan_source import plan_submission_deadline
from tests.support.domain import NOW
from tests.support.market_prices import leave_out_prices
from tests.support.metering import connect
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.official_schedule import single_page_kgup_day
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.settlement_snapshots import settlement

pytestmark = pytest.mark.django_db(transaction=True)
MARKET_ZONE = ZoneInfo("Europe/Istanbul")


class _SolarScheduleProvider(EpiasClient):
    plant = EpiasPlant(811, "40W000000000811Z", "Measured solar plant", "Solar")
    unit = EpiasScheduleUnit(841, "40W000000000841Z", "Solar market unit")

    def __init__(self) -> None:
        self.collected: list[date] = []

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return (self.plant,)

    def resolve_settlement_plant(self, eic: str) -> EpiasPlant:
        assert eic == self.plant.eic
        return EpiasPlant(819, eic, self.plant.name, self.plant.short_name)

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        assert self.plant.eic is not None
        return (EpiasPmsPlant(831, self.plant.eic),)

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert pms_plant_id == 831
        return (self.unit,)

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        return (31, 32)

    def bulk_schedule_units(
        self, organization_ids: tuple[int, ...], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        assert organization_ids == (31, 32)
        return ((31, self.unit), (32, EpiasScheduleUnit(842, "40W000000000842Z", self.unit.name)))

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        assert organization_id == 31
        return (self.unit,)

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        assert (organization_id, uevcb_id) == (31, self.unit.id)
        self.collected.append(target_date)
        return self._day(target_date)

    def first_kgup_days(
        self,
        organization_id: int,
        uevcb_id: int,
        first: date,
        last: date,
        *,
        deadline: float | None = None,
    ) -> dict[date, OfficialKgupDay]:
        assert (organization_id, uevcb_id) == (31, self.unit.id)
        days = (first + timedelta(days=offset) for offset in range((last - first).days + 1))
        return {day: self._day(day) for day in days}

    def _day(self, target_date: date) -> OfficialKgupDay:
        midnight = datetime.combine(target_date, time.min, MARKET_ZONE).astimezone(UTC)
        return single_page_kgup_day(
            31,
            self.unit.id,
            target_date,
            NOW,
            tuple(
                OfficialKgupHour(midnight + index * HOUR, Decimal(12 if index == 12 else 0))
                for index in range(24)
            ),
        )


def test_existing_verified_epias_connection_bootstraps_archived_plans_for_comparison_and_export(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leave_out_prices(monkeypatch)
    read = series_reads
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    provider = _SolarScheduleProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    assert provider.plant.eic is not None
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - timedelta(days=5))
        connected = connect(read.plant, read.system.admin, provider, identity=provider.plant)
    assert not OfficialScheduleMapping.objects.exists()
    actors = register_actors(StubBroker())
    dispatch_metering = dict(phases(actors, NOW))["metering"]
    dispatch = dispatch_metering()
    assert not dispatch.error
    discovery = ScheduleDiscoveryJob.objects.get()
    assert discovery.dispatched_at == NOW
    assert discovery.connection_revision.connection_id == connected.pk
    actors[OFFICIAL_SCHEDULE_DISCOVERY.actor](discovery.pk)
    discovery.refresh_from_db()
    assert discovery.status == EpiasJobStatus.SUCCEEDED

    mapping = OfficialScheduleMapping.objects.get(plant=read.plant)
    assert mapping.source == "epias_pms"
    assert mapping.pms_plant_id == 831
    assert mapping.plant_eic == provider.plant.eic
    assert mapping.connection_revision_id == discovery.connection_revision_id
    assert mapping.measurement_basis is None
    [unit] = list(mapping.units.all())
    assert (unit.organization_id, unit.uevcb_id, unit.uevcb_eic) == (31, 841, provider.unit.eic)

    targets = [local_day(offset) for offset in (0, -1, -2)]
    for target in targets[:2]:
        dispatch = dispatch_metering()
        assert not dispatch.error
        job = OfficialScheduleJob.objects.get(
            mapping=mapping,
            status=EpiasJobStatus.PENDING,
            dispatched_at=NOW,
        )
        assert job.target_date == target
        actors[OFFICIAL_SCHEDULE.actor](job.pk)
        job.refresh_from_db()
        assert job.status == EpiasJobStatus.SUCCEEDED
        if target == targets[0]:
            # Past plans follow the past readings that are due.
            assert not dispatch_metering().error
            assert not OfficialScheduleJob.objects.filter(status=EpiasJobStatus.PENDING).exclude(
                dispatched_at=None
            )
            from pyracast.metering.market_priority import METER
            from pyracast.metering.models import MarketAccount

            reserved_kind, reserved_id = MarketAccount.objects.values_list("kind", "work_id").get(
                pk=1
            )
            assert reserved_kind == METER
            assert reserved_id is not None
            MeterRequirement.objects.filter(background=True).update(available_at=NOW + HOUR)
            actors[METER](reserved_id)
    assert not OfficialScheduleJob.objects.filter(
        mapping=mapping, target_date=local_day(1)
    ).exists()
    assert provider.collected == targets[:2]
    assert OfficialScheduleJob.objects.get(target_date=targets[2]).status == "succeeded"

    configuration = read.plant.current_configuration
    assert configuration is not None
    settlement(
        connected,
        configuration,
        local_day(-1),
        value=18,
        identity={
            "id": connected.settlement_plant_id,
            "eic": connected.eic,
            "name": connected.name,
        },
    )
    read.issue(-1, issued_at=datetime.combine(local_day(-2), time(10), MARKET_ZONE), power_mw=9)
    # Unconfirmed mapping basis -> plan_state == "missing", forecast still scored.
    answer = read.read("performance")
    assert answer["plan_state"] == "missing"
    [day] = answer["days"]
    assert day["plan_state"] == "missing"
    assert day["plan_error_total_mwh"] is None
    assert day["forecast_error_average_mwh"] == pytest.approx(9.0)
    noon = next(
        h
        for h in day["hours"]
        if datetime.fromisoformat(h["start"]).astimezone(MARKET_ZONE).hour == 12
    )
    assert (noon["planned_energy_mwh"], noon["actual_energy_mwh"], noon["forecast_energy_mwh"]) == (
        None,
        18.0,
        9.0,
    )
    response = read.client.get(read.path("performance/export"), headers={"Accept-Language": "en"})
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.content))
    try:
        assert wb.sheetnames == ["Days", "Hours", "About"]
    finally:
        wb.close()


def _official_snapshot(read: SeriesReads, basis: MeasurementBasis | None) -> datetime:
    return official_day(read, official_mapping(read, basis), -1)


def test_plan_results_only_carry_slim_customer_fields_and_ignore_company_plans(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    target = local_day(-1)
    read.issue(-1, issued_at=datetime.combine(local_day(-2), time(11), MARKET_ZONE), power_mw=10)
    read.meter(-1, 8)
    company_plan(read, -1, {12: 15}, priced=True)
    _official_snapshot(read, MeasurementBasis.NET_EXPORT)
    result = plant_production_comparison(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        start_date=local_day(-2),
        end_date=target,
        official_plan_read=OFFICIAL_PLAN_READ,
    )
    missing, day = result.days
    assert missing.plan_state == "missing"
    assert day.plan_state == "paired"
    assert day.plan_error_total_mwh is not None

    public = read.read("performance", start_date=target.isoformat(), end_date=target.isoformat())
    assert "plan_comparison" not in public
    assert "dispatch-sheet-1" not in str(public)
    assert "retrieved_at" not in str(public)
    assert set(public["days"][0]) == {
        "evidence",
        "worst_plan",
        "worst_forecast",
        "date",
        "reason",
        "forecast_slot_at",
        "forecast_updated_at",
        "forecast_calculated_afterwards",
        "assumed_state",
        "provisional_production",
        "provisional_record_days",
        "plan_state",
        "compared_intervals",
        "forecast_error_total_mwh",
        "forecast_error_average_mwh",
        "forecast_error_share",
        "plan_error_share",
        "score_intervals",
        "plan_error_total_mwh",
        "plan_error_average_mwh",
        "lower_error",
        "plan_matches_forecast",
        "hours",
    }


def test_automatic_kgup_pairs_pre_1530_forecasts_and_excludes_after_1530(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in range(-5, 0):
        official_day(read, mapping, offset)
        read.meter(offset, 8)
    for offset in range(-5, -2):
        retrospective_plan_issue(read, offset, time(9, 50), power_mw=6)
    morning_m2 = datetime.combine(local_day(-3), time(9, 50), MARKET_ZONE)
    read.issue(-2, issued_at=morning_m2, power_mw=3)
    # 13:00 is before 15:30 -> paired on day -2; 16:00 is after 15:30 -> excluded on day -1.
    afternoon_m2 = datetime.combine(local_day(-3), time(13, 0), MARKET_ZONE)
    read.issue(-2, issued_at=afternoon_m2, power_mw=7)
    after_1530_m1 = datetime.combine(local_day(-2), time(16, 0), MARKET_ZONE)
    read.issue(-1, issued_at=after_1530_m1, power_mw=8)

    answer = read.read(
        "performance",
        start_date=local_day(-5).isoformat(),
        end_date=local_day(-1).isoformat(),
    )
    *paired_days, late_only_day = answer["days"]
    for day in paired_days:
        assert day["plan_state"] == "paired"
        assert day["forecast_slot_at"] is not None
        assert day["plan_error_total_mwh"] is not None
    assert parse_datetime(paired_days[-1]["forecast_slot_at"]) == afternoon_m2
    assert late_only_day["plan_state"] == "missing"
    assert late_only_day["forecast_slot_at"] is None
    assert late_only_day["forecast_error_share"] is None
    assert late_only_day["plan_error_share"] == 0.955
    assert late_only_day["score_intervals"] == 11
    assert not any(hour["scored"] for hour in late_only_day["hours"])
    assert late_only_day["reason"] == "no_forecast_before_1530"
    assert answer["plan_state"] == "paired"
    assert answer["compared_days"] == 4


def test_automatic_kgup_keeps_daylight_rows_and_respects_fixed_forecast_times(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={3: 5, 12: 12})
    slot_11 = datetime.combine(local_day(-2), time(11, 0), MARKET_ZONE)
    slot_16 = datetime.combine(local_day(-2), time(16, 0), MARKET_ZONE)
    read.issue(-1, slot_at=slot_11, issued_at=slot_11, power_mw=9)
    read.issue(-1, slot_at=slot_16, issued_at=slot_16, power_mw=8)
    read.meter(-1, 8, by_hour={7: 0, 17: 0})
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=plan_day_start(read, -1) + 23 * HOUR
    ).delete()

    answer = read.read("performance")
    [day] = answer["days"]
    local_hours = [
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour for row in day["hours"]
    ]
    assert local_hours == list(range(7, 18))
    assert OfficialScheduleHour.objects.filter(snapshot__mapping=mapping).count() == 24
    assert parse_datetime(day["forecast_slot_at"]) == slot_11
    assert day["plan_state"] == "paired"
    assert day["compared_intervals"] == 11
    noon = day["hours"][local_hours.index(12)]
    assert (noon["planned_energy_mwh"], noon["actual_energy_mwh"], noon["forecast_energy_mwh"]) == (
        12.0,
        8.0,
        9.0,
    )

    at_late = read.read("performance", forecast_time="16:00")
    assert at_late["plan_state"] == "late"
    assert at_late["plan_error_share"] is None
    assert at_late["forecast_error_share"] == 0.222
    assert at_late["days"][0]["plan_state"] == "late"
    assert all(h["planned_energy_mwh"] is None for h in at_late["days"][0]["hours"])


@pytest.mark.parametrize(
    ("region_timezone", "expected_plan_state", "expect_kgup_column"),
    [("Europe/Istanbul", "missing", True), ("Europe/Berlin", "none", False)],
)
def test_automatic_kgup_exports_plain_comparison_without_an_official_plan(
    series_reads: SeriesReads,
    region_timezone: str,
    expected_plan_state: str,
    expect_kgup_column: bool,
) -> None:
    read = series_reads
    region = read.system.region
    region.timezone = region_timezone
    region.save(update_fields=["timezone"])
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.issue(
        -1,
        issued_at=datetime.combine(local_day(-2), time(9, 50), ZoneInfo(region_timezone)),
        power_mw=11,
    )
    read.meter(-1, 8)

    answer = read.read("performance")
    assert answer["plan_state"] == expected_plan_state
    assert answer["days"][0]["plan_state"] == expected_plan_state
    assert answer["days"][0]["plan_error_total_mwh"] is None
    assert answer["days"][0]["compared_intervals"] > 0
    assert answer["forecast_error_share"] == 0.375
    assert answer["plan_error_share"] is None

    response = read.client.get(read.path("performance/export"), headers={"Accept-Language": "en"})
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.content))
    try:
        assert wb.sheetnames == ["Days", "Hours", "About"]
        headers = [str(cell.value or "") for cell in wb["Hours"][1]]
        assert ("KGÜP (MWh)" in headers) is expect_kgup_column
        labels, row = wb["Days"].values
        assert row[labels.index("Forecast Error / production (%)")] == 37.5
        plan_share = "KGÜP Error / production (%)"
        facts = {str(label): value for label, value in wb["About"].values}
        assert (plan_share in labels) is expect_kgup_column
        assert ("KGÜP (production plan) Error / production (%)" in facts) is expect_kgup_column
        if expect_kgup_column:
            assert row[labels.index(plan_share)] is None
            assert facts["KGÜP (production plan) Error / production (%)"] is None
    finally:
        wb.close()


@pytest.mark.parametrize(
    ("basis", "configured"),
    [(None, True), (MeasurementBasis.AC_GENERATION, True), (MeasurementBasis.NET_EXPORT, False)],
)
def test_first_kgup_cannot_score_without_matching_verified_meter(
    series_reads: SeriesReads,
    basis: MeasurementBasis | None,
    configured: bool,
) -> None:
    read = series_reads
    _official_snapshot(read, basis)
    read.issue(-1, issued_at=datetime.combine(local_day(-2), time(10), MARKET_ZONE), power_mw=9)
    read.meter(-1, 8)
    if not configured:
        read.plant.current_configuration = None
        read.plant.save(update_fields=("current_configuration",))

    answer = read.read("performance")
    [day] = answer["days"]
    assert answer["plan_state"] == "missing"
    assert day["plan_state"] == "missing"
    assert answer["plan_error_total_mwh"] is None
    assert day["plan_error_total_mwh"] is None
    assert day["lower_error"] is None
    if configured:
        assert day["compared_intervals"] == 11
        assert all(h["planned_energy_mwh"] is None for h in day["hours"])
    else:
        assert day["compared_intervals"] == 0


def test_a_plan_without_forecast_or_meter_remains_tenant_scoped(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={12: Decimal("10")})
    answer = read.read("performance")
    assert answer["plan_state"] == "missing"
    assert answer["compared_days"] == 0
    assert answer["plan_error_total_mwh"] is None
    noon = next(
        h
        for h in answer["days"][0]["hours"]
        if datetime.fromisoformat(h["start"]).astimezone(MARKET_ZONE).hour == 12
    )
    assert noon["planned_energy_mwh"] == 10.0
    assert noon["forecast_energy_mwh"] is None
    assert noon["actual_energy_mwh"] is None

    outsider = User.objects.create_user("plan-outsider")
    tenant = Tenant.objects.create(name="Other plan workspace")
    Membership.objects.create(tenant=tenant, user=outsider)
    client = Client()
    client.force_login(outsider)
    denied = client.get(read.path("performance"))
    assert denied.status_code == 403


@pytest.mark.parametrize("duplicate", [False, True])
def test_incomplete_or_duplicate_forecast_hours_cannot_score(
    series_reads: SeriesReads, duplicate: bool
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={12: Decimal("3"), 13: Decimal("4")})
    read.issue(
        -1,
        issued_at=datetime.combine(local_day(-2), time(10), MARKET_ZONE),
        power_mw=5,
        repeated_hour=12 if duplicate else None,
        missing_hour_energy=None if duplicate else 12,
    )
    read.meter(-1, energy_mwh=3)

    answer = read.read("performance")
    [day] = answer["days"]
    assert day["compared_intervals"] == 0
    assert day["reason"] == "invalid_forecast_data"
    assert day["plan_state"] == "missing"


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_single_unit_live_shape_with_closed_earlier_period_stays_deterministic(
    series_reads: SeriesReads, stable_workbook: None
) -> None:
    read = series_reads
    provider = _SolarScheduleProvider()
    meter = connect(read.plant, read.system.admin, provider, identity=provider.plant)
    earlier = discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)
    assert earlier is not None
    earlier.ends_before = local_day(-2)
    earlier.save(update_fields=["ends_before"])
    current = discover_official_schedule_mapping(meter.pk, meter.revision, now=NOW, client=provider)
    assert current is not None
    assert current.pk != earlier.pk
    assert current.starts_on == earlier.ends_before
    receipt = collect_official_schedule(current.pk, local_day(-1), client=provider)
    assert receipt is not None
    snapshot = receipt.snapshot
    assert snapshot is not None
    start = plan_day_start(read, -1)
    hours = official_schedule_hours(read.plant, start, start + 24 * HOUR, known_by=NOW)
    assert [
        (
            h.interval_start,
            h.interval_end,
            h.planned_mwh,
            h.retrieved_at,
            h.measurement_basis,
            h.snapshot_id,
            h.mapping_id,
            h.matches_meter,
        )
        for h in hours
    ] == [
        (
            start + i * HOUR,
            start + (i + 1) * HOUR,
            Decimal(12 if i == 12 else 0),
            NOW,
            None,
            snapshot.pk,
            current.pk,
            True,
        )
        for i in range(24)
    ]
    read.issue(-1, issued_at=datetime.combine(local_day(-2), time(10), MARKET_ZONE), power_mw=9)
    api1 = read.client.get(read.path("performance"), headers={"Accept-Language": "en"})
    api2 = read.client.get(read.path("performance"), headers={"Accept-Language": "en"})
    wb1 = read.client.get(read.path("performance/export"), headers={"Accept-Language": "en"})
    wb2 = read.client.get(read.path("performance/export"), headers={"Accept-Language": "en"})
    assert api1.status_code == api2.status_code == wb1.status_code == wb2.status_code == 200
    assert api1.content == api2.content
    assert wb1.content == wb2.content


def test_lower_error_hour_and_summary_shown_value_tie_rule() -> None:
    q_hour = Decimal("0.001")
    q_sum = Decimal("0.01")

    assert rounded_decimal(Decimal("-0.0001"), quantum=q_hour) == Decimal("0.000")
    assert rounded_decimal(Decimal("1e20"), quantum=q_sum) == Decimal("1e20")

    # Per hour: the difference is that of the two shown figures, and a tie of it returns None.
    actual = Decimal("77.6")
    assert shown_difference(actual=actual, expected=Decimal("76.5"), quantum=Decimal(1)) == Decimal(
        1
    )
    over = shown_difference(actual=Decimal(0), expected=Decimal("10.0004"), quantum=q_hour)
    under = shown_difference(actual=Decimal(0), expected=Decimal("-9.9996"), quantum=q_hour)
    assert lower_error_hour(over, under) is None
    assert lower_error_hour(None, Decimal("1")) is None
    assert lower_error_hour(Decimal("1"), None) is None
    assert lower_error_hour(Decimal("0.002"), Decimal("-0.003")) == "forecast"
    assert lower_error_hour(Decimal("-0.004"), Decimal("0.003")) == "plan"

    # Per card/summary: ordered pair (rounded_total, rounded_avg)
    assert (
        lower_error_summary(None, Decimal("1"), Decimal("1"), Decimal("1"), quantum=q_sum) is None
    )
    # Both rounded total and rounded average tie -> None
    assert (
        lower_error_summary(
            Decimal("10.004"), Decimal("10.004"), Decimal("9.996"), Decimal("9.996"), quantum=q_sum
        )
        is None
    )
    # Rounded totals tie at 0.01, but rounded average breaks tie (0.00 < 0.01) -> "forecast"
    assert (
        lower_error_summary(
            Decimal("0.009"), Decimal("0.0045"), Decimal("0.011"), Decimal("0.0055"), quantum=q_sum
        )
        == "forecast"
    )
    assert (
        lower_error_summary(
            Decimal("0.011"), Decimal("0.0055"), Decimal("0.009"), Decimal("0.0045"), quantum=q_sum
        )
        == "plan"
    )
    assert (
        lower_error_summary(
            Decimal("10.00"), Decimal("1.00"), Decimal("12.00"), Decimal("1.20"), quantum=q_sum
        )
        == "forecast"
    )
    assert (
        lower_error_summary(
            Decimal("12.00"), Decimal("1.20"), Decimal("10.00"), Decimal("1.00"), quantum=q_sum
        )
        == "plan"
    )


def test_load_official_plan_hours_returns_empty_without_reader_or_outside_market_zone(
    series_reads: SeriesReads,
) -> None:
    from pyracast.plants.plan_comparison import load_official_plan_hours

    day = local_day(-1)
    assert (
        load_official_plan_hours(
            series_reads.plant,
            day,
            day,
            NOW,
            official_read=None,
            zone_name="Europe/Istanbul",
        )
        == {}
    )
    assert (
        load_official_plan_hours(
            series_reads.plant,
            day,
            day,
            NOW,
            official_read=OFFICIAL_PLAN_READ,
            zone_name="Europe/Berlin",
        )
        == {}
    )


def test_paired_overflow_keeps_average_finite_and_handles_unrepresentable_total(
    series_reads: SeriesReads,
) -> None:
    from tests.support.invariants import stored_again

    def _forbid_non_finite(token: str) -> NoReturn:
        raise ValueError(f"Non-finite JSON constant: {token}")

    q_sum = Decimal("0.01")
    assert rounded_decimal(Decimal("1e308"), quantum=q_sum) == Decimal("1e308")
    assert rounded_decimal(Decimal("2e308"), quantum=q_sum) == Decimal("2e308")
    assert lower_error_hour(Decimal("1e308"), Decimal("10")) == "plan"
    assert (
        lower_error_summary(
            Decimal("2e308"), Decimal("1e308"), Decimal("20"), Decimal("1"), quantum=q_sum
        )
        == "plan"
    )
    assert (
        lower_error_summary(
            Decimal("2e308"),
            Decimal("1e308"),
            Decimal("2e308"),
            Decimal("1e308"),
            quantum=q_sum,
        )
        is None
    )

    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-2, -1):
        slot = datetime.combine(local_day(offset - 1), time(9, 50), MARKET_ZONE)
        issue = read.issue(offset, issued_at=slot, power_mw=0)
        assert issue.payloads is not None
        issue.payloads["60"]["intervals"][12]["energy_mwh"] = 1e308
        issue.payloads["60"]["daylight"]["energy_mwh"] = 1e308
        issue.payloads["60"]["energy_mwh"] = 1e308
        stored_again(issue)
        read.meter(offset, energy_mwh=0)
        official_day(read, mapping, offset, energy={12: Decimal("10")})
    read.client.raise_request_exception = False

    response = read.client.get(
        read.path("performance"),
        {"start_date": local_day(-2).isoformat(), "end_date": local_day(-1).isoformat()},
    )

    assert response.status_code == 200, response.content[:200]
    answer = json.loads(response.content, parse_constant=_forbid_non_finite)
    assert answer["plan_state"] == "paired"
    assert answer["compared_days"] == 2
    assert answer["forecast_error_total_mwh"] is None
    assert isfinite(answer["forecast_error_average_mwh"])
    expected_avg = 1e308 / answer["days"][0]["compared_intervals"]
    assert answer["forecast_error_average_mwh"] == pytest.approx(expected_avg)
    assert answer["plan_error_total_mwh"] == 20.0
    assert answer["lower_error"] == "plan"
    assert [day["forecast_error_total_mwh"] for day in answer["days"]] == [1e308, 1e308]
    assert all(day["lower_error"] == "plan" for day in answer["days"])


@pytest.mark.parametrize(
    ("forecast_by_hour", "plan_by_hour"),
    [
        (
            {10: 10.4, 11: 11.5, 12: 12.49, 13: 13.5, 14: 0.4},
            {
                10: Decimal("10"),
                11: Decimal("12"),
                12: Decimal("12"),
                13: Decimal("14"),
                14: Decimal("0"),
            },
        ),
        (
            {10: 10.14, 11: 11.25, 12: 12.34, 13: 13.45, 14: 0.04},
            {
                10: Decimal("10.1"),
                11: Decimal("11.3"),
                12: Decimal("12.3"),
                13: Decimal("13.5"),
                14: Decimal("0.0"),
            },
        ),
        (
            {10: 10.124, 11: 11.235, 12: 12.344, 13: 13.455, 14: 0.004},
            {
                10: Decimal("10.12"),
                11: Decimal("11.24"),
                12: Decimal("12.34"),
                13: Decimal("13.46"),
                14: Decimal("0.00"),
            },
        ),
    ],
)
def test_plan_matching_compared_forecast_at_plan_decimals_suppresses_highlights(
    series_reads: SeriesReads,
    forecast_by_hour: dict[int, float],
    plan_by_hour: dict[int, Decimal],
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={h: 10.0 for h in forecast_by_hour})
    read.issue(
        -1,
        issued_at=datetime.combine(local_day(-2), time(9, 50), MARKET_ZONE),
        power_mw=0,
        by_hour=forecast_by_hour,
    )
    official_day(read, mapping, -1, energy=plan_by_hour)

    answer = read.read(
        "performance", start_date=local_day(-1).isoformat(), end_date=local_day(-1).isoformat()
    )
    assert answer["plan_state"] == "paired"
    assert answer["forecast_error_share"] is not None
    assert answer["plan_error_share"] is not None
    assert answer["lower_error"] is None
    [day] = answer["days"]
    assert day["forecast_error_share"] == answer["forecast_error_share"]
    assert day["plan_error_share"] == answer["plan_error_share"]
    if forecast_by_hour[10] == 10.4:
        assert (day["forecast_error_share"], day["plan_error_share"]) == (0.35, 0.36)
    assert day["plan_matches_forecast"] == {"kind": "compared", "forecast_time": None}
    assert day["lower_error"] is None
    assert all(hour["lower_error"] is None for hour in day["hours"])
    # Both columns keep their values even where the last decimal differs.
    h11 = next(
        h
        for h in day["hours"]
        if datetime.fromisoformat(h["start"]).astimezone(MARKET_ZONE).hour == 11
    )
    assert h11["forecast_energy_mwh"] == pytest.approx(forecast_by_hour[11])
    assert h11["planned_energy_mwh"] == pytest.approx(float(plan_by_hour[11]))


def test_plan_match_rejects_one_hour_difference_too_few_positive_hours_and_equal_error_ties(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # Day -3: 4+ positive hours match except 1 hour differs -> not the same.
    read.meter(-3, 0, by_hour={10: 10, 11: 10, 12: 10, 13: 10, 14: 10})
    read.issue(
        -3,
        issued_at=datetime.combine(local_day(-4), time(9, 50), MARKET_ZONE),
        power_mw=0,
        by_hour={10: 11, 11: 12, 12: 13, 13: 14, 14: 15},
    )
    official_day(
        read,
        mapping,
        -3,
        energy={
            10: Decimal("11"),
            11: Decimal("12"),
            12: Decimal("13"),
            13: Decimal("14"),
            14: Decimal("16"),
        },
    )

    # Day -2: only 3 positive plan hours (all match) -> too few positive hours.
    read.meter(-2, 0, by_hour={10: 10, 11: 10, 12: 10})
    read.issue(
        -2,
        issued_at=datetime.combine(local_day(-3), time(9, 50), MARKET_ZONE),
        power_mw=0,
        by_hour={10: 11, 11: 12, 12: 13},
    )
    official_day(
        read,
        mapping,
        -2,
        energy={10: Decimal("11"), 11: Decimal("12"), 12: Decimal("13")},
    )

    # Day -1: equal absolute error from different values (actual 10, forecast 12, plan 8): tie only.
    read.meter(-1, 0, by_hour={10: 10, 11: 10, 12: 10, 13: 10})
    read.issue(
        -1,
        issued_at=datetime.combine(local_day(-2), time(9, 50), MARKET_ZONE),
        power_mw=0,
        by_hour={10: 12, 11: 12, 12: 12, 13: 12},
    )
    official_day(
        read,
        mapping,
        -1,
        energy={10: Decimal("8"), 11: Decimal("8"), 12: Decimal("8"), 13: Decimal("8")},
    )

    answer = read.read(
        "performance", start_date=local_day(-3).isoformat(), end_date=local_day(-1).isoformat()
    )
    day_diff, day_three, day_tie = answer["days"]
    assert day_diff["plan_matches_forecast"] is None
    assert day_diff["lower_error"] == "forecast"
    assert day_three["plan_matches_forecast"] is None
    assert day_tie["plan_matches_forecast"] is None
    assert day_tie["lower_error"] is None


def test_plan_matches_newest_other_pre_1530_forecast_version_and_leaves_no_plan_days_null(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = OfficialScheduleMapping.objects.create(
        plant=read.plant,
        starts_on=local_day(-1),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        plant_eic=production_plant_code(read.plant.pk),
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping,
        organization_id=17,
        uevcb_id=29,
        uevcb_eic="40W0123456789ABC",
    )

    read.meter(-2, 10.0)
    read.issue(
        -2, issued_at=datetime.combine(local_day(-3), time(9, 50), MARKET_ZONE), power_mw=12.0
    )

    # Day -1: Automatic picks 12:50 (closest to actual 15), while plan equals 09:50 as updated at
    # 15:00 (even though 09:50 later got a post-15:30 version) and 08:50 also matches.
    deadline = plan_submission_deadline(local_day(-1))
    read.meter(-1, 15.0)
    slot_0850 = datetime.combine(local_day(-2), time(8, 50), MARKET_ZONE)
    slot_0950 = datetime.combine(local_day(-2), time(9, 50), MARKET_ZONE)
    slot_1250 = datetime.combine(local_day(-2), time(12, 50), MARKET_ZONE)
    read.issue(-1, slot_at=slot_0850, issued_at=slot_0850, power_mw=11.0)
    issue_0950 = read.issue(-1, slot_at=slot_0950, issued_at=slot_0950, power_mw=9.0)
    assert issue_0950.payloads is not None
    for number, energy, committed_at in (
        (1, 11.0, deadline - timedelta(minutes=30)),
        (2, 20.0, deadline + timedelta(hours=1)),
    ):
        payloads = deepcopy(issue_0950.payloads)
        for row in payloads["60"]["intervals"]:
            row.update(energy_mwh=energy, partial_energy_mwh=energy, mean_power_mw=energy)
        MethodIssueVersion.objects.create(
            issue=issue_0950,
            plant=read.plant,
            capacity=issue_0950.capacity,
            version_number=number,
            call_fingerprint=str(number) * 64,
            day_fingerprint=str(number) * 64,
            incident_revision_ids=[],
            reason="outage_record",
            calculated_at=committed_at,
            committed_at=committed_at,
            inputs=issue_0950.inputs,
            diagnostics=issue_0950.diagnostics,
            payloads=payloads,
            steps=issue_0950.steps,
            stages=issue_0950.stages,
        )
    read.issue(-1, slot_at=slot_1250, issued_at=slot_1250, power_mw=14.0)
    official_day(read, mapping, -1, energy={h: Decimal("11.0") for h in range(7, 18)})

    answer = read.read(
        "performance", start_date=local_day(-2).isoformat(), end_date=local_day(-1).isoformat()
    )
    day_no_plan, day_paired = answer["days"]
    assert answer["plan_state"] == "paired"
    assert answer["forecast_error_share"] == 0.067
    assert answer["plan_error_share"] == 0.267
    assert day_no_plan["plan_state"] == "none"
    assert day_no_plan["plan_matches_forecast"] is None
    assert day_no_plan["forecast_error_share"] == pytest.approx(0.2)
    assert day_paired["plan_state"] == "paired"
    assert day_paired["plan_matches_forecast"] == {"kind": "other", "forecast_time": "15:00"}
    assert day_paired["lower_error"] == "forecast"
    [manual] = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
        forecast_time="09:50",
    )["days"]
    assert manual["hours"][0]["forecast_energy_mwh"] == 20
    assert manual["plan_matches_forecast"] == {"kind": "other", "forecast_time": "15:00"}


@pytest.mark.parametrize(
    ("planned", "forecast_hours"),
    [(Decimal("10.123"), 3), (Decimal("10.1234"), 4)],
    ids=["an hour without a forecast", "a fourth decimal"],
)
def test_plan_is_not_the_same_as_an_incomplete_or_coarser_forecast(
    planned: Decimal, forecast_hours: int
) -> None:
    keys = [(NOW + index * HOUR, NOW + (index + 1) * HOUR) for index in range(4)]
    earlier = ForecastOption(
        2,
        NOW,
        day_ahead=True,
        intervals=dict.fromkeys(keys[:forecast_hours], planned),
        slot_at=NOW,
    )
    plan = dict.fromkeys(keys, planned)
    assert (
        match_plan_to_forecast(plan, dict.fromkeys(keys, Decimal(9)), (earlier,), MARKET_ZONE)
        is None
    )
