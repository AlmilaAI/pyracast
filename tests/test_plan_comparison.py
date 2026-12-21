from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from typing import Any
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
from pyracast.forecast_method.contract import Member
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedules import (
    collect_official_schedule,
    discover_official_schedule_mapping,
    official_schedule_hours,
)
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import (
    OFFICIAL_SCHEDULE,
    OFFICIAL_SCHEDULE_DISCOVERY,
    register_actors,
)
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.models import (
    MeasurementBasis,
    ProductionObservation,
)
from pyracast.plants.performance import plant_production_comparison
from pyracast.plants.plan_comparison import PlanMode, PlanSource
from tests.support.domain import NOW
from tests.support.invariants import stored_again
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
from tests.support.settlement_calibration import settlement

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
        midnight = datetime.combine(target_date, time.min, MARKET_ZONE).astimezone(UTC)
        return single_page_kgup_day(
            organization_id,
            uevcb_id,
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
    for target in targets:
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
    assert not OfficialScheduleJob.objects.filter(
        mapping=mapping, target_date=local_day(1)
    ).exists()
    assert provider.collected == targets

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
    summary, day = _comparison(read)
    assert summary["source"] == "first_kgup"
    assert summary["matched_hours"] == 0
    noon = day["plan_comparison"]["hours"][12]
    assert (noon["planned_energy_mwh"], noon["actual_energy_mwh"], noon["forecast_energy_mwh"]) == (
        12,
        18,
        9,
    )
    comparison = read.compare(-2, -1)
    assert comparison[0]["plan_comparison"]["planned_hours"] == 24
    response = read.client.get(
        read.path("performance/export"),
        {"plan_source": "first_kgup"},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content))["First KGÜP"]
    assert [sheet[f"{column}14"].value for column in "BCDE"] == [12, 18, 9, None]


def _comparison(read: SeriesReads, mode: str = "live") -> tuple[dict[str, Any], dict[str, Any]]:
    data = read.read("performance", plan_mode=mode)
    [day] = data["days"]
    return data["plan_comparison"], day


def _official_snapshot(read: SeriesReads, basis: MeasurementBasis | None) -> datetime:
    return official_day(read, official_mapping(read, basis), -1)


@pytest.mark.parametrize(
    ("mode", "source"),
    [
        ("automatic", "epias_first_kgup"),
        ("live", "epias_first_kgup"),
        ("historical", "epias_first_kgup"),
        ("live", "company"),
        ("historical", "company"),
    ],
)
def test_plan_results_only_carry_customer_dates(
    series_reads: SeriesReads, mode: PlanMode, source: PlanSource
) -> None:
    read = series_reads
    target = local_day(-1)
    cutoff = plan_day_start(read, -1) - 12 * HOUR
    read.issue(-1, issued_at=cutoff - HOUR)
    retrospective_plan_issue(read, -1, time(9))
    read.meter(-1)
    company = source == "company"
    if company:
        company_plan(read, -1, {12: 15}, priced=True)
    else:
        _official_snapshot(read, MeasurementBasis.AC_GENERATION)
    result = plant_production_comparison(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        start_date=local_day(-2),
        end_date=target,
        verify_plan_replays=verified_plan_replays,
        official_plan_read=OFFICIAL_PLAN_READ,
        plan_mode=mode,
        plan_source=None if mode == "automatic" else source,
    )
    missing, day = result["days"]
    assert missing["plan_comparison"] is None
    plan = day["plan_comparison"]
    assert plan["source"] == source
    assert plan["measurement_basis_matches"] is company
    assert plan["comparison_cutoff_at"] == cutoff
    assert plan["decision_at"] == (cutoff if company else None)
    public_fields = {
        "forecast_basis",
        "source",
        "measurement_basis",
        "measurement_basis_matches",
        "decision_at",
        "comparison_cutoff_at",
        "forecast_slot_at",
        "forecast_issued_at",
        "forecast_calculated_at",
        "forecast_configuration_assumed",
        "planned_hours",
        "matched_hours",
        "planned_energy_mwh",
        "forecast_energy_mwh",
        "plan_error_mwh",
        "forecast_error_mwh",
        "plan_hourly_mae_mwh",
        "forecast_hourly_mae_mwh",
        "hourly_verdict",
        "daily_verdict",
        "hours",
    }
    assert set(plan) == public_fields | {"forecast_id", "forecast_version_id"}
    [public] = read.compare(-1, -1, plan_mode=mode)
    assert set(public["plan_comparison"]) == public_fields


def test_automatic_kgup_compares_only_the_selected_forecast_available_by_noon(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in range(-5, 0):
        official_day(read, mapping, offset)
        read.meter(offset, 8)
    for offset in range(-5, -2):
        retrospective_plan_issue(read, offset, time(9, 50))
    for offset in (-2, -1):
        morning = datetime.combine(local_day(offset - 1), time(9, 50), MARKET_ZONE)
        read.issue(offset, issued_at=morning, power_mw=3)
    afternoon = datetime.combine(local_day(-2), time(13), MARKET_ZONE)
    read.issue(-1, issued_at=afternoon, power_mw=17)

    answer = read.read(
        "performance",
        start_date=local_day(-5).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    *eligible, late = answer["days"]
    for day in eligible:
        plan = day["plan_comparison"]
        assert day["forecast_slot_at"] is not None
        assert plan["forecast_slot_at"] == day["forecast_slot_at"]
        by_interval = {(hour["start"], hour["end"]): hour for hour in day["hours"]}
        for hour in plan["hours"]:
            predicted = by_interval[hour["start"], hour["end"]]["predicted_energy_mwh"]
            assert hour["forecast_energy_mwh"] == predicted
    assert parse_datetime(late["forecast_slot_at"]) == afternoon
    plan = late["plan_comparison"]
    assert plan["planned_energy_mwh"] == 12
    assert plan["forecast_slot_at"] is None
    assert plan["plan_hourly_mae_mwh"] is None
    summary = answer["plan_comparison"]
    assert summary["compared_hour_days"] == 4
    assert summary["historical_forecast_days"] == 3
    assert summary["live_forecast_days"] == 1


@pytest.mark.parametrize(
    "after_cutoff", [False, True], ids=["both-qualified", "closest-after-noon"]
)
def test_automatic_kgup_scores_the_closest_forecast_published_by_the_cutoff(
    series_reads: SeriesReads, after_cutoff: bool
) -> None:
    read = series_reads
    _official_snapshot(read, MeasurementBasis.NET_EXPORT)
    cutoff = datetime.combine(local_day(-2), time(12), MARKET_ZONE)
    older = read.issue(-1, issued_at=cutoff - 3 * HOUR, power_mw=5)
    read.issue(-1, issued_at=cutoff - HOUR, power_mw=12)
    expected = older
    if after_cutoff:
        expected = read.issue(-1, issued_at=cutoff + timedelta(minutes=1), power_mw=4)
    read.meter(-1, energy_mwh=2)

    [day] = read.compare(-1, -1, plan_mode="automatic", plan_source="first_kgup")
    plan = day["plan_comparison"]
    assert plan["forecast_issued_at"] == (None if after_cutoff else day["issue"]["issued_at"])
    assert plan["matched_hours"] == (0 if after_cutoff else 11)
    [noon] = [
        hour
        for hour in plan["hours"]
        if datetime.fromisoformat(hour["start"]).astimezone(MARKET_ZONE).hour == 12
    ]
    assert noon["forecast_energy_mwh"] == (None if after_cutoff else 5)
    assert parse_datetime(day["issue"]["issued_at"]) == expected.issued_at
    forecast = read.forecast(-1)
    assert day["issue"] == forecast["issue"]

    live, live_day = _comparison(read)
    assert parse_datetime(live_day["plan_comparison"]["forecast_slot_at"]) == cutoff - HOUR
    assert live["forecast_hourly_mae_mwh"] == 10
    assert live["compared_plan_days"] == 0
    assert (live["forecast_daily_mae_mwh"], live["plan_daily_mae_mwh"]) == (None, None)


def test_automatic_kgup_keeps_daylight_rows_and_the_complete_official_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    cutoff = datetime.combine(local_day(-2), time(12), MARKET_ZONE)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={3: 5, 12: 12})
    chosen = read.issue(-1, slot_at=cutoff - HOUR, issued_at=cutoff, power_mw=9)
    later = read.issue(-1, slot_at=cutoff, issued_at=cutoff + timedelta(minutes=1), power_mw=20)
    read.meter(-1, 8, by_hour={7: 0, 17: 0})
    late_hour = ProductionObservation.objects.get(
        plant=read.plant, starts_at=plan_day_start(read, -1) + 23 * HOUR
    )
    late_hour.delete()
    query = {"plan_mode": "automatic", "plan_source": "first_kgup"}

    answer = read.read("performance", **query)
    [day] = answer["days"]
    plan = day["plan_comparison"]
    local_hours = [
        datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour for row in plan["hours"]
    ]
    assert local_hours == list(range(7, 18))
    assert plan["planned_hours"] == answer["plan_comparison"]["planned_hours"] == 11
    assert plan["planned_energy_mwh"] == 17
    assert OfficialScheduleHour.objects.filter(snapshot__mapping=mapping).count() == 24
    assert plan["hours"][0]["planned_energy_mwh"] == plan["hours"][0]["actual_energy_mwh"] == 0
    assert plan["hours"][-1]["planned_energy_mwh"] == plan["hours"][-1]["actual_energy_mwh"] == 0
    noon = plan["hours"][local_hours.index(12)]
    assert (noon["planned_energy_mwh"], noon["actual_energy_mwh"], noon["forecast_energy_mwh"]) == (
        12,
        8,
        None,
    )
    assert plan["forecast_issued_at"] is None
    assert day["measured_energy_mwh"] == 168
    assert plan["plan_error_mwh"] == 17 - day["measured_energy_mwh"]
    assert parse_datetime(day["issue"]["issued_at"]) == later.issued_at
    assert answer["plan_comparison"]["financial_scenario"]["savings"] is None

    at_later_slot = read.read("performance", forecast_time="12:00", **query)
    assert parse_datetime(at_later_slot["days"][0]["issue"]["issued_at"]) == later.issued_at
    assert at_later_slot["days"][0]["plan_comparison"]["forecast_issued_at"] is None
    assert at_later_slot["plan_comparison"]["matched_hours"] == 0
    at_earlier_slot = read.read("performance", forecast_time="11:00", **query)
    [earlier_day] = at_earlier_slot["days"]
    assert parse_datetime(earlier_day["issue"]["issued_at"]) == chosen.issued_at
    earlier_plan = earlier_day["plan_comparison"]
    assert parse_datetime(earlier_plan["forecast_issued_at"]) == chosen.issued_at
    assert earlier_plan["plan_error_mwh"] == 17 - earlier_day["measured_energy_mwh"]
    assert earlier_day["error_mwh"] == earlier_day["predicted_energy_mwh"] - 168
    assert earlier_plan["matched_hours"] == 11
    assert earlier_plan["hours"][local_hours.index(12)]["forecast_energy_mwh"] == 9

    unmatched_response = read.client.get(
        read.path("performance/export"),
        query | {"forecast_time": "12:00"},
        headers={"Accept-Language": "en"},
    )
    assert unmatched_response.status_code == 200
    unmatched_workbook = load_workbook(BytesIO(unmatched_response.content))
    assert unmatched_workbook.sheetnames == [
        "Daily comparison",
        "Hourly comparison",
        "Forecast basis",
    ]
    assert unmatched_workbook["Hourly comparison"]["D7"].value == 20
    assert unmatched_workbook["Hourly comparison"]["E7"].value == 12

    assert unmatched_workbook["Daily comparison"]["F2"].value == plan["plan_error_mwh"]
    assert unmatched_workbook["Hourly comparison"].tables["HourlyComparison"].ref == "A1:I12"
    assert unmatched_workbook["Hourly comparison"]["I7"].value == later.slot_at.astimezone(
        MARKET_ZONE
    ).replace(tzinfo=None)
    assert [unmatched_workbook["Hourly comparison"][f"E{row}"].value for row in (2, 12)] == [0, 0]

    late_hour.energy_mwh = 5
    late_hour.save()
    [filled] = read.read("performance", forecast_time="11:00", **query)["days"]
    filled_plan = filled["plan_comparison"]
    assert filled["measured_energy_mwh"] == 173
    assert filled["error_mwh"] == earlier_day["error_mwh"] - 5
    assert filled_plan["plan_error_mwh"] == earlier_plan["plan_error_mwh"] - 5
    assert filled_plan["planned_energy_mwh"] == 17
    assert filled_plan["matched_hours"] == 11

    workbook_response = read.client.get(
        read.path("performance/export"),
        query | {"forecast_time": "11:00"},
        headers={"Accept-Language": "en"},
    )
    assert workbook_response.status_code == 200
    daily = load_workbook(BytesIO(workbook_response.content))["Daily comparison"]
    assert daily["E2"].value == filled["error_mwh"]
    assert daily["F2"].value == filled_plan["plan_error_mwh"]
    assert "retrieved_at" not in plan


@pytest.mark.parametrize("assumed", [False, True])
def test_automatic_kgup_does_not_substitute_a_verified_older_forecast(
    series_reads: SeriesReads,
    assumed: bool,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.retrospective(-4, time(8, 40), power_mw=7)
    for offset in (-3, -2, -1):
        official_day(read, mapping, offset, energy={} if offset == -3 else None)
        read.meter(offset, 8)
    retrospective_plan_issue(read, -3, time(8, 40), power_mw=6, assumed=assumed)
    unverified = read.retrospective(-3, time(9, 40), power_mw=40)
    live = read.issue(
        -2,
        issued_at=datetime.combine(local_day(-3), time(10), MARKET_ZONE),
        power_mw=9,
        missing_hour_energy=8,
    )
    read.issue(
        -2,
        slot_at=datetime.combine(local_day(-3), time(9), MARKET_ZONE),
        issued_at=datetime.combine(local_day(-3), time(11), MARKET_ZONE),
        power_mw=40,
    )
    retrospective_plan_issue(read, -1, time(8, 40), power_mw=40, assumed=False)
    query = {"plan_mode": "automatic"}
    old_query = {
        "start_date": local_day(-3).isoformat(),
        "end_date": local_day(-3).isoformat(),
        **query,
    }
    old = read.read("performance", **old_query)
    mixed_query = old_query | {
        "start_date": local_day(-4).isoformat(),
        "end_date": local_day(-1).isoformat(),
    }
    mixed = read.read("performance", **mixed_query)
    no_plan, historic_day, live_day, missing_day = mixed["days"]
    assert no_plan["plan_comparison"] is None
    assert no_plan["predicted_energy_mwh"] > 0
    historic_plan = historic_day["plan_comparison"]
    assert historic_day == old["days"][0]
    assert parse_datetime(historic_day["forecast_slot_at"]) == unverified.slot_at
    assert historic_plan["forecast_slot_at"] is None
    assert historic_plan["forecast_calculated_at"] is None
    assert historic_plan["forecast_configuration_assumed"] is None
    assert historic_plan["forecast_issued_at"] is None
    assert historic_plan["matched_hours"] == 0
    assert historic_plan["planned_energy_mwh"] == 0
    assert parse_datetime(live_day["issue"]["issued_at"]) == live.issued_at
    assert parse_datetime(live_day["plan_comparison"]["forecast_issued_at"]) == live.issued_at
    assert missing_day["plan_comparison"]["forecast_slot_at"] is None
    assert mixed["plan_comparison"]["historical_forecast_days"] == 0
    assert mixed["plan_comparison"]["live_forecast_days"] == 1
    assert mixed["plan_comparison"]["matched_hours"] == live_day["plan_comparison"]["matched_hours"]

    for language, titles in (
        (
            "en",
            ("Daily comparison", "Hourly comparison"),
        ),
        (
            "tr",
            (
                "Günlük karş\u0131laşt\u0131rma",
                "Saatlik karş\u0131laşt\u0131rma",
            ),
        ),
    ):
        response = read.client.get(
            read.path("performance/export"), mixed_query, headers={"Accept-Language": language}
        )
        assert response.status_code == 200
        workbook = load_workbook(BytesIO(response.content))
        assert workbook.sheetnames == [
            *titles,
            "Forecast basis" if language == "en" else "Tahmin temeli",
        ]
        daily, hourly, basis = workbook.worksheets
        assert "ForecastBasis" in basis.tables
        assert [daily[f"D{row}"].value for row in (2, 3)] == [None, 0]
        no_plan_row = next(
            row
            for row in hourly.iter_rows(min_row=2, values_only=True)
            if row[0] == datetime.combine(local_day(-4), time(12))
        )
        assert no_plan_row[3] == 7
        assert no_plan_row[4] is None
        plan_only = next(
            row
            for row in hourly.iter_rows(min_row=2, values_only=True)
            if row[0] == datetime.combine(local_day(-1), time(12))
        )
        assert plan_only[2:] == (8, None, 12, None, 4, None, None)


@pytest.mark.parametrize(
    ("region_timezone", "availability"),
    [("Europe/Istanbul", "missing_plan"), ("Europe/Berlin", "not_applicable")],
)
def test_automatic_kgup_exports_plain_comparison_without_an_official_plan(
    series_reads: SeriesReads, region_timezone: str, availability: str
) -> None:
    read = series_reads
    region = read.system.region
    region.timezone = region_timezone
    region.save(update_fields=["timezone"])
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.issue(-1, power_mw=11)
    read.meter(-1, 8)
    query = {"plan_mode": "automatic"}

    answer = read.read("performance", **query)
    assert answer["plan_comparison"]["availability"] == availability
    assert answer["days"][0]["predicted_energy_mwh"] > 0
    assert answer["days"][0]["plan_comparison"] is None
    if region_timezone != "Europe/Istanbul":
        legacy = read.read("performance", plan_source="first_kgup")
        assert legacy["plan_comparison"]["availability"] == "missing_mapping"
        assert legacy["days"] == answer["days"]

    response = read.client.get(
        read.path("performance/export"), query, headers={"Accept-Language": "en"}
    )
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content))
    assert workbook.sheetnames == ["Daily comparison", "Hourly comparison", "Forecast basis"]
    assert workbook["Daily comparison"].max_column == 8
    assert workbook["Hourly comparison"].max_column == 7


@pytest.mark.parametrize("historical", [False, True])
def test_first_kgup_selects_forecast_as_of_market_cutoff_and_exports_provenance(
    series_reads: SeriesReads,
    historical: bool,
) -> None:
    read = series_reads
    cutoff = datetime.combine(local_day(-2), time(12), MARKET_ZONE)
    firm = company_plan(read, -1, {12: 30}, priced=True)
    company_plan(read, -2, {12: 10})
    _official_snapshot(read, MeasurementBasis.NET_EXPORT)
    chosen = read.issue(-1, slot_at=cutoff - HOUR, issued_at=cutoff, power_mw=9)
    later = read.issue(-1, slot_at=cutoff, issued_at=cutoff + timedelta(minutes=1), power_mw=20)
    if historical:
        chosen = retrospective_plan_issue(read, -1, time(11, 59), power_mw=6, assumed=False)
        retrospective_plan_issue(read, -1, time(12, 1), power_mw=40, assumed=False)
    read.meter(-1, 8)

    summary, day = _comparison(read, "historical" if historical else "live")
    report = day["plan_comparison"]
    assert summary["source"] == "first_kgup"
    assert summary["availability"] == "available"
    assert summary["planned_hours"] == 24
    assert summary["matched_hours"] > 0
    assert summary["financial_scenario"]["savings"] is None
    assert summary["financial_scenario"]["priced_hours"] == 0
    assert summary["financial_scenario"]["reason"] == "missing_costs"
    assert report["source"] == "first_kgup"
    assert "source_version" not in report
    assert report["decision_at"] is None
    assert parse_datetime(report["comparison_cutoff_at"]) == cutoff
    assert "retrieved_at" not in report
    assert parse_datetime(report["forecast_slot_at"]) == chosen.slot_at
    assert parse_datetime(day["issue"]["issued_at"]) == later.issued_at
    assert report["planned_energy_mwh"] == 12
    assert report["hours"][0]["planned_energy_mwh"] == 0
    noon = report["hours"][12]
    assert noon["planned_energy_mwh"] == 12
    assert noon["actual_energy_mwh"] == 8
    assert noon["forecast_energy_mwh"] == (6 if historical else 9)
    assert noon["savings"] is None
    earlier, official = read.compare(-2, -1, plan_source="first_kgup")
    assert earlier["plan_comparison"] is None
    assert official["plan_comparison"]["source"] == "first_kgup"
    earlier, firm_day = read.compare(-2, -1, plan_source="company")
    assert earlier["plan_comparison"]["source"] == "company"
    assert parse_datetime(firm_day["plan_comparison"]["decision_at"]) == firm.decision_at
    assert "retrieved_at" not in firm_day["plan_comparison"]

    workbook_response = read.client.get(
        read.path("performance/export"),
        {"plan_source": "first_kgup", "plan_mode": "historical" if historical else "live"},
        headers={"Accept-Language": "en"},
    )
    assert workbook_response.status_code == 200, workbook_response.content
    workbook = load_workbook(BytesIO(workbook_response.content))
    sheet = workbook["First KGÜP simulation" if historical else "First KGÜP"]
    assert sheet["B1"].value == "First KGÜP (MWh)"
    assert sheet["F1"].value == "Comparison cutoff"
    assert sheet["G1"].value == ("Forecast time" if historical else "Forecast publication time")
    assert sheet.max_column == 7
    assert sheet["F14"].value == cutoff.replace(tzinfo=None)
    assert sheet["G14"].value == (chosen.slot_at if historical else chosen.issued_at).astimezone(
        MARKET_ZONE
    ).replace(tzinfo=None)
    assert sheet.tables["PlantPlanComparison"].ref == "A1:G25"


@pytest.mark.parametrize(
    ("basis", "configured"),
    [(None, True), (MeasurementBasis.AC_GENERATION, True), (MeasurementBasis.NET_EXPORT, False)],
)
def test_first_kgup_displays_but_cannot_score_without_matching_verified_meter(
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

    summary, day = _comparison(read)
    report = day["plan_comparison"]
    assert summary["source"] == "first_kgup"
    assert summary["incompatible_plan_days"] == 1
    assert summary["planned_hours"] == 24
    assert summary["matched_hours"] == 0
    assert summary["plan_hourly_mae_mwh"] is None
    assert summary["financial_scenario"]["savings"] is None
    assert report["measurement_basis"] == basis
    assert report["measurement_basis_matches"] is False
    assert report["planned_energy_mwh"] == 12
    assert report["plan_error_mwh"] is None
    assert report["forecast_hourly_mae_mwh"] is None
    assert report["hours"][12]["planned_energy_mwh"] == 12
    actual, forecast = (8, 9) if configured else (None, None)
    assert report["hours"][12]["actual_energy_mwh"] == actual
    assert report["hours"][12]["forecast_energy_mwh"] == forecast

    response = read.client.get(
        read.path("performance/export"),
        {"plan_source": "first_kgup"},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content))["First KGÜP"]
    assert [sheet[f"{column}14"].value for column in "BCDE"] == [12, actual, forecast, None]
    assert sheet["E1"].comment is not None
    assert "verified common metering basis" in sheet["E1"].comment.text
    assert report["plan_hourly_mae_mwh"] is None
    assert summary["forecast_closer_days"] == summary["plan_closer_days"] == 0
    assert summary["equal_days"] == summary["compared_plan_days"] == 0
    assert summary["forecast_hourly_error_sum_mwh"] is None
    assert summary["plan_hourly_error_sum_mwh"] is None


def test_first_kgup_distinguishes_unmapped_and_unavailable_and_keeps_company_history(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    company_plan(read, -1, {12: 20})
    summary, _ = _comparison(read)
    assert summary["source"] == "company"
    automatic = read.read("performance", plan_mode="automatic")
    assert automatic["plan_comparison"]["source"] == "first_kgup"
    assert automatic["plan_comparison"]["availability"] == "missing_mapping"
    assert automatic["days"][0]["plan_comparison"] is None
    conflicting = read.client.get(
        read.path("performance"), {"plan_mode": "automatic", "plan_source": "company"}
    )
    assert conflicting.status_code == 400
    for reason in ("missing_mapping", "missing_plan"):
        result = read.read("performance", plan_source="first_kgup")
        assert result["days"][0]["plan_comparison"] is None
        assert result["plan_comparison"]["source"] == "first_kgup"
        assert result["plan_comparison"]["availability"] == reason
        if reason == "missing_mapping":
            official_mapping(read, None)
    unsupported = read.client.get(read.path("performance"), {"plan_source": "dpp"})
    assert unsupported.status_code == 400
    multiple_sources = read.client.get(
        read.path("performance"),
        {"plan_source": ["first_kgup", "company"]},
    )
    assert multiple_sources.status_code == 400


def test_plan_compares_both_errors_and_costs_on_identical_hours_with_earlier_live_issue(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 18, 13: 2, 14: 0}, priced=True)
    early = read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    later = read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    read.meter(-1, energy_mwh=8)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=plan_day_start(read, -1) + 14 * HOUR
    ).delete()

    summary, day = _comparison(read)
    report = day["plan_comparison"]
    assert parse_datetime(day["issue"]["issued_at"]) == later.issued_at
    assert parse_datetime(report["decision_at"]) == plan.decision_at
    assert parse_datetime(report["forecast_issued_at"]) == early.issued_at
    assert report["forecast_calculated_at"] is None
    assert report["planned_energy_mwh"] is None
    assert (report["plan_hourly_mae_mwh"], report["forecast_hourly_mae_mwh"]) == (8, 2)
    hours = report["hours"]
    assert [row["planned_energy_mwh"] for row in hours] == [18, 2, 0]
    assert [row["forecast_energy_mwh"] for row in hours] == [10, 10, 10]
    assert [row["actual_energy_mwh"] for row in hours] == [8, 8, None]
    assert [Decimal(row["savings"]) if row["savings"] else None for row in hours] == [80, 4, None]
    assert (summary["matched_hours"], summary["planned_hours"]) == (2, 3)
    assert (summary["plan_hourly_mae_mwh"], summary["forecast_hourly_mae_mwh"]) == (8, 2)
    scenario = summary["financial_scenario"]
    assert (scenario["status"], scenario["currency"], scenario["priced_hours"]) == (
        "available",
        "TRY",
        2,
    )
    assert (Decimal(scenario["plan_cost"]), Decimal(scenario["pyracast_cost"])) == (
        Decimal(124),
        Decimal(40),
    )
    assert Decimal(scenario["savings"]) == 84


def test_daily_verdict_is_populated_only_in_automatic_mode_when_forecasts_differ(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, dict.fromkeys(range(24), 10))
    # Keep company plan cutoff before 12:00 so the later issue qualifies for automatic First KGÜP.
    stored_again(plan, decision_at=plan_day_start(read, -1) - 13 * HOUR)
    early = read.issue(-1, issued_at=plan.decision_at, power_mw=9)
    later = read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 0), power_mw=11)
    read.meter(-1, energy_mwh=8)

    # Live plan mode: main day uses the later issue while plan comparison uses the earlier issue.
    live_summary, live_day = _comparison(read, "live")
    assert parse_datetime(live_day["issue"]["issued_at"]) == later.issued_at
    assert parse_datetime(live_day["plan_comparison"]["forecast_issued_at"]) == early.issued_at
    assert live_day["error_mwh"] is not None
    assert live_day["plan_comparison"]["plan_error_mwh"] is not None
    assert live_day["plan_comparison"]["daily_verdict"] is None
    assert live_summary["daily_verdict"] is None

    # Historical mode: day figure and hourly plan comparison can come from different issues.
    historical_summary, historical_day = _comparison(read, "historical")
    assert historical_day["error_mwh"] is not None
    assert historical_day["plan_comparison"]["plan_error_mwh"] is not None
    assert historical_day["plan_comparison"]["daily_verdict"] is None
    assert historical_summary["daily_verdict"] is None

    # Automatic mode: day and plan share the same forecast, so both daily verdicts are populated.
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(24), Decimal("10")))
    auto_summary, auto_day = _comparison(read, "automatic")
    assert auto_day["plan_comparison"]["daily_verdict"] is not None
    assert auto_day["plan_comparison"]["daily_verdict"] == auto_summary["daily_verdict"]


@pytest.mark.parametrize("assumed", [False, True])
def test_historical_mode_uses_only_retrospective_reference_before_company_decision(
    series_reads: SeriesReads, assumed: bool
) -> None:
    read = series_reads
    plan = company_plan(read, -1, dict.fromkeys(range(24), 1))
    old = retrospective_plan_issue(read, -1, time(8, 0), power_mw=3, assumed=assumed)
    retrospective_plan_issue(read, -1, time(14, 0), power_mw=5)
    read.meter(-1, energy_mwh=0)

    live, live_day = _comparison(read)
    assert live_day["predicted_energy_mwh"] is not None
    assert live["matched_hours"] == 0
    assert live["financial_scenario"]["reason"] == "no_matched_hours"
    assert live_day["plan_comparison"]["planned_energy_mwh"] == 24
    historical, historical_day = _comparison(read, "historical")
    assert (historical["mode"], historical["historical_forecast_days"]) == ("historical", 1)
    assert historical["historical_assumed_days"] == int(assumed)
    assert historical["live_forecast_days"] == 0
    assert historical["matched_hours"] == 24
    assert historical["forecast_hourly_mae_mwh"] == 3
    assert historical["compared_plan_days"] == 0
    assert (historical["forecast_daily_mae_mwh"], historical["plan_daily_mae_mwh"]) == (None, None)
    assert historical["financial_scenario"]["reason"] == "missing_costs"
    assert historical_day["predicted_energy_mwh"] == live_day["predicted_energy_mwh"]
    report = historical_day["plan_comparison"]
    assert parse_datetime(report["decision_at"]) == plan.decision_at
    assert parse_datetime(report["forecast_slot_at"]) == old.slot_at
    assert parse_datetime(report["forecast_calculated_at"]) == old.issued_at
    assert report["forecast_configuration_assumed"] is assumed
    assert report["forecast_issued_at"] is None


@pytest.mark.parametrize("defect", ["future_cycle", "wrong_hash", "missing_manifest"])
def test_replay_requires_retained_weather_with_a_cycle_before_the_decision(
    series_reads: SeriesReads, defect: str
) -> None:
    read = series_reads
    company_plan(read, -1, {12: 10})
    read.meter(-1, energy_mwh=8)
    if defect == "missing_manifest":
        read.retrospective(-1, time(8, 0), power_mw=3)
    else:
        issue = retrospective_plan_issue(read, -1, time(8, 0), power_mw=3)
        run = issue.inputs["target_runs"][Member.ICON_GLOBAL.value]
        if defect == "future_cycle":
            run["initialised_at"] = (issue.slot_at + timedelta(days=1)).isoformat()
        else:
            run["sha256"] = "e" * 64
        stored_again(issue)

    summary, day = _comparison(read, "historical")
    assert day["predicted_energy_mwh"] is not None
    assert day["plan_comparison"]["forecast_configuration_assumed"] is None
    assert summary["historical_forecast_days"] == summary["matched_hours"] == 0


def test_a_malformed_newest_replay_falls_back_to_auditable_older_weather(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    company_plan(read, -1, {12: 10})
    read.meter(-1, energy_mwh=8)
    older = retrospective_plan_issue(read, -1, time(8, 0), power_mw=3, assumed=False)
    newer = retrospective_plan_issue(read, -1, time(9, 0), power_mw=4, assumed=True)
    stored_again(newer, inputs={**newer.inputs, "target_runs": None})

    summary, day = _comparison(read, "historical")
    assert summary["historical_forecast_days"] == summary["matched_hours"] == 1
    assert summary["historical_assumed_days"] == 0
    report = day["plan_comparison"]
    assert parse_datetime(report["forecast_slot_at"]) == older.slot_at
    assert report["forecast_configuration_assumed"] is False


def test_a_plan_remains_visible_without_any_eligible_forecast_or_meter_but_is_tenant_scoped(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    company_plan(read, -1, {12: 0})
    summary, day = _comparison(read)
    assert (summary["planned_hours"], summary["matched_hours"]) == (1, 0)
    report = day["plan_comparison"]
    [hour] = report["hours"]
    assert hour["planned_energy_mwh"] == 0
    assert hour["forecast_energy_mwh"] is hour["actual_energy_mwh"] is None
    outsider = User.objects.create_user("plan-outsider")
    tenant = Tenant.objects.create(name="Other plan workspace")
    Membership.objects.create(tenant=tenant, user=outsider)
    client = Client()
    client.force_login(outsider)
    denied = client.get(read.path("performance"), {"plan_mode": "historical"})
    assert denied.status_code == 403
    assert summary["forecast_hourly_error_sum_mwh"] is None
    assert summary["plan_hourly_error_sum_mwh"] is None


@pytest.mark.parametrize("duplicate", [False, True])
def test_incomplete_or_duplicate_forecast_hours_cannot_score(
    series_reads: SeriesReads, duplicate: bool
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 3, 13: 4})
    read.issue(
        -1,
        issued_at=plan.decision_at,
        power_mw=5,
        repeated_hour=12 if duplicate else None,
        missing_hour_energy=None if duplicate else 12,
    )
    read.meter(-1, energy_mwh=3)

    summary, day = _comparison(read)
    assert summary["matched_hours"] == (0 if duplicate else 1)
    missing, intact = day["plan_comparison"]["hours"]
    assert missing["forecast_energy_mwh"] is None
    assert missing["actual_energy_mwh"] == missing["planned_energy_mwh"] == 3
    assert intact["forecast_energy_mwh"] == (None if duplicate else 5)


def test_two_large_forecasts_keep_mae_finite_when_absolute_totals_overflow(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 4, 13: 4}, priced=True)
    issue = read.issue(-1, issued_at=plan.decision_at, power_mw=0)
    assert issue.payloads is not None
    day_start = plan_day_start(read, -1)
    for row in issue.payloads["60"]["intervals"]:
        if datetime.fromisoformat(row["start"]) in {day_start + 12 * HOUR, day_start + 13 * HOUR}:
            row["energy_mwh"] = 1e308
    stored_again(issue)
    read.meter(-1, energy_mwh=0)

    summary, day = _comparison(read)
    assert summary["matched_hours"] == 2
    assert day["plan_comparison"]["matched_hours"] == 2
    assert summary["forecast_hourly_mae_mwh"] == 1e308
    assert summary["plan_hourly_mae_mwh"] == 4.0
    assert summary["financial_scenario"]["reason"] == "out_of_range"
    assert summary["financial_scenario"]["savings"] is None
    assert summary["forecast_hourly_error_sum_mwh"] is None
    assert summary["plan_hourly_error_sum_mwh"] is None


def test_out_of_range_forecast_hourly_error_sum_hides_both_totals(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 1, 13: 1})
    issue = read.issue(-1, issued_at=plan.decision_at, power_mw=0)
    assert issue.payloads is not None
    day_start = plan_day_start(read, -1)
    for row in issue.payloads["60"]["intervals"]:
        if datetime.fromisoformat(row["start"]) in {day_start + 12 * HOUR, day_start + 13 * HOUR}:
            row["energy_mwh"] = 5e12
    stored_again(issue)
    read.meter(-1, 0)

    summary, _ = _comparison(read)
    assert summary["matched_hours"] == 2
    assert summary["forecast_hourly_mae_mwh"] == 5000000000000.0
    assert summary["plan_hourly_mae_mwh"] == 1.0
    assert summary["forecast_hourly_error_sum_mwh"] is None
    assert summary["plan_hourly_error_sum_mwh"] is None


def test_range_hourly_totals_exclude_a_forecast_published_after_noon(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-3, -2, -1):
        official_day(read, mapping, offset)
        read.meter(offset, 8)
        published = datetime.combine(
            local_day(offset - 1), time(13) if offset == -1 else time(9, 50), MARKET_ZONE
        )
        read.issue(offset, issued_at=published, power_mw=3)

    query = {"start_date": local_day(-3).isoformat(), "plan_mode": "automatic"}
    full = read.read("performance", **query, end_date=local_day(-1).isoformat())
    assert full["days"][-1]["plan_comparison"]["forecast_slot_at"] is None
    summary = full["plan_comparison"]
    assert (summary["compared_hour_days"], summary["matched_hours"]) == (2, 22)
    assert (summary["forecast_hourly_mae_mwh"], summary["plan_hourly_mae_mwh"]) == (5.0, 7.64)
    assert summary["forecast_hourly_error_sum_mwh"] == 110.0
    assert summary["plan_hourly_error_sum_mwh"] == 168.0
    shorter = read.read("performance", **query, end_date=local_day(-2).isoformat())
    assert shorter["plan_comparison"]["forecast_hourly_error_sum_mwh"] == 110.0
    assert shorter["plan_comparison"]["plan_hourly_error_sum_mwh"] == 168.0


def test_hourly_forecast_beyond_a_float_does_not_hide_the_company_plan(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 0})
    issue = read.issue(-1, issued_at=plan.decision_at)
    assert issue.payloads is not None
    issue.payloads["60"]["intervals"][12]["energy_mwh"] = 10**310
    stored_again(issue)

    summary, day = _comparison(read)
    assert summary["matched_hours"] == 0
    [hour] = day["plan_comparison"]["hours"]
    assert hour["forecast_energy_mwh"] is None
    assert hour["planned_energy_mwh"] == 0


def test_mismatched_basis_preserves_the_imported_company_values_and_suppresses_meter_data(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 12})
    start = plan_day_start(read, -1)
    read.issue(-1, issued_at=plan.decision_at)
    read.meter(-1, energy_mwh=5)
    response = read.client.post(
        read.path("production-plan"),
        {
            "plans": [
                {
                    "target_date": local_day(-1).isoformat(),
                    "decision_at": (plan.decision_at + timedelta(minutes=1)).isoformat(),
                    "measurement_basis": "ac_generation",
                    "source_version": "later-plan",
                    "hours": [{"starts_at": (start + 12 * HOUR).isoformat(), "energy_mwh": "35"}],
                }
            ]
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.json()

    summary, day = _comparison(read)
    assert summary["incompatible_plan_days"] == summary["planned_hours"] == 1
    assert day["measured_energy_mwh"] == 120
    report = day["plan_comparison"]
    assert report["measurement_basis"] == "ac_generation"
    assert report["measurement_basis_matches"] is False
    assert "source_version" not in report
    [hour] = report["hours"]
    assert hour["planned_energy_mwh"] == 35
    assert hour["actual_energy_mwh"] is None
    assert summary["matched_hours"] == 0


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_single_unit_live_shape_with_closed_earlier_period_stays_byte_equal(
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
    query = {"plan_source": "first_kgup"}
    api, workbook = [
        read.client.get(read.path(path), query, headers={"Accept-Language": "en"})
        for path in ("performance", "performance/export")
    ]
    assert api.status_code == workbook.status_code == 200
    assert api.json()["days"][0]["plan_comparison"]["hours"][12]["planned_energy_mwh"] == 12
    assert load_workbook(BytesIO(workbook.content))["First KGÜP"]["B14"].value == 12
    assert (
        sha256(api.content).hexdigest()
        == "7e102360324c79ef2613da4e23709589f67b382495a39a73a1af74938ed74f5d"
    )
    assert (
        sha256(workbook.content).hexdigest()
        == "b4f163a6cc7bab44a0e20cc42fd2b649b01adb873c288480c5eca9302ba00af3"
    )


def test_paired_verdict_precision_overflow_and_display_tie_rule() -> None:
    from pyracast.plants.plan_comparison import paired_verdict

    assert paired_verdict([], [], quantum=Decimal("0.01")) is None
    assert paired_verdict([Decimal("1")], [], quantum=Decimal("0.01")) is None

    # Exact percentage rounding edge cases moved from browser
    assert paired_verdict([Decimal("57.71")], [Decimal("58")], quantum=Decimal("0.01")) == {
        "closer": "forecast",
        "margin_mwh": 0.29,
        "error_reduction_percent": 1,
    }
    assert paired_verdict([Decimal("57.71")], [Decimal("57.9")], quantum=Decimal("0.01")) == {
        "closer": "forecast",
        "margin_mwh": 0.19,
        "error_reduction_percent": 0,
    }
    assert paired_verdict(
        [Decimal("5000000000")], [Decimal("999999999999.99")], quantum=Decimal("0.01")
    ) == {
        "closer": "forecast",
        "margin_mwh": 994999999999.99,
        "error_reduction_percent": 99,
    }
    assert paired_verdict([Decimal("1")], [Decimal("1e308")], quantum=Decimal("0.01")) == {
        "closer": "forecast",
        "margin_mwh": 1e308,
        "error_reduction_percent": 100,
    }
    assert (
        paired_verdict(
            [Decimal("1e308"), Decimal("1e308")], [Decimal("1"), Decimal("1")], mean=False
        )
        is None
    )
    assert paired_verdict(
        [Decimal("1e308"), Decimal("1e308")], [Decimal("1"), Decimal("1")], mean=True
    ) == {
        "closer": "plan",
        "margin_mwh": 1e308,
        "error_reduction_percent": 100,
    }
    assert paired_verdict([Decimal("1e20")], [Decimal("1e20")], quantum=Decimal("0.01")) == {
        "closer": "equal",
        "margin_mwh": 0.0,
        "error_reduction_percent": None,
    }
    # Sub-half-display-unit margin becomes a tie (E1)
    assert paired_verdict([Decimal("0.002")], [Decimal("0.006")], quantum=Decimal("0.01")) == {
        "closer": "equal",
        "margin_mwh": 0.0,
        "error_reduction_percent": None,
    }
    # Exact half-display-unit margin (0.005 -> 0.01) is visible and wins
    assert paired_verdict([Decimal("0.002")], [Decimal("0.007")], quantum=Decimal("0.01")) == {
        "closer": "forecast",
        "margin_mwh": 0.01,
        "error_reduction_percent": 71,
    }
