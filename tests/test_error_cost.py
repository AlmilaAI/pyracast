from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from time import perf_counter
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import translation
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.error_cost import (
    DeviationTerms,
    Direction,
    ImbalanceTerms,
    PriceLimits,
    PriceSteps,
)
from pyracast.incidents.models import IncidentKind, OutageEffect
from pyracast.incidents.operations import create_incident, finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.market_rules.models import MarketDecision
from pyracast.market_rules.register import Entry, record, revision
from pyracast.metering.final_plans import deviation_plans, seed_final_plans
from pyracast.metering.market_price_models import (
    BalanceDirection,
    MarketPrice,
    PriceSeries,
    SystemDirection,
)
from pyracast.metering.models import EpiasSourceKind, OfficialRequest, OfficialScheduleUnit
from pyracast.metering.official_publication_runtime import run_official_publication
from pyracast.plants.capacity import Row as CapacityRow
from pyracast.plants.capacity import StorageSpec
from pyracast.plants.error_cost_month import (
    CostPair,
    ErrorCostDayRates,
    MarketHourPrice,
    _classify_hour,
    parse_month,
    quantize_kurus,
)
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    ObservationQuality,
    ProductionObservation,
    SchemeKind,
    SellerKind,
    SupportPriceUnit,
)
from pyracast.plants.performance import ComparedInterval
from pyracast.plants.regime import RegimeRow
from tests.support.domain import NOW, make_system
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import enrol_capacity
from tests.support.official_schedule_jobs import Bulk
from tests.support.production_changes import provider
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

STEPPED_2026_SHORT = ImbalanceTerms(
    Decimal("0.06"),
    Decimal("0.03"),
    PriceSteps(Decimal("100"), Decimal("100"), Decimal("1.05")),
    PriceLimits(Decimal(0), Decimal(4500), Decimal(4500)),
)
STEPPED_2026_SURPLUS = ImbalanceTerms(
    Decimal("0.03"),
    Decimal("0.06"),
    PriceSteps(Decimal("100"), Decimal("100"), Decimal("1.05")),
    PriceLimits(Decimal(0), Decimal(4500), Decimal(4500)),
)
STEPPED_2026_BALANCED = ImbalanceTerms(
    Decimal("0.03"),
    Decimal("0.03"),
    PriceSteps(Decimal("100"), Decimal("100"), Decimal("1.05")),
    PriceLimits(Decimal(0), Decimal(4500), Decimal(4500)),
)
DEV_2026 = DeviationTerms(Decimal("0.08"), Decimal("0.05"), Decimal("750"))


def _seed_market_day(
    day: date,
    *,
    ptf: Decimal = Decimal("2000"),
    smf: Decimal = Decimal("2500"),
    direction: str = BalanceDirection.SHORT,
    publication: int = 1,
    skip_smf: bool = False,
    skip_direction: bool = False,
) -> None:
    start, end = local_day_bounds(day, MARKET_ZONE.key)
    hours = int((end - start) // HOUR)
    ptf_rows = [
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=start + i * HOUR,
            publication=publication,
            price=ptf,
            first_seen_at=NOW,
        )
        for i in range(hours)
    ]
    MarketPrice.objects.bulk_create(ptf_rows)
    if not skip_smf:
        smf_rows = [
            MarketPrice(
                series=PriceSeries.SYSTEM_MARGINAL,
                starts_at=start + i * HOUR,
                publication=publication,
                price=smf,
                first_seen_at=NOW,
            )
            for i in range(hours)
        ]
        MarketPrice.objects.bulk_create(smf_rows)
    if not skip_direction:
        dir_rows = [
            SystemDirection(
                starts_at=start + i * HOUR,
                publication=publication,
                direction=direction,
                first_seen_at=NOW,
            )
            for i in range(hours)
        ]
        SystemDirection.objects.bulk_create(dir_rows)


def _seed_licensed_regime(
    read: SeriesReads,
    *,
    seller: str = SellerKind.SELF,
    scheme: str | None = SchemeKind.MARKET,
    price: Decimal | None = None,
    unit: str = SupportPriceUnit.TL_MWH,
    scheme_ends_on: date | None = None,
    first_day: date = date(2025, 1, 1),
    second_row: RegimeRow | None = None,
) -> None:
    from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin

    PlantRegimeRow.objects.filter(regime__plant=read.plant).delete()
    PlantRegime.objects.filter(plant=read.plant).delete()
    regime = PlantRegime.objects.create(
        plant=read.plant,
        revision=1,
        origin=RegimeOrigin.WORKSPACE,
        recorded_at=NOW,
        actor=read.system.member,
    )
    rows = [
        PlantRegimeRow(
            plant=read.plant,
            regime=regime,
            entry=1,
            first_day=first_day,
            licence_kind=LicenceKind.LICENSED,
            seller=seller,
            scheme=scheme,
            support_price=price,
            field_sources={"support_price": "declared"} if price is not None else {},
            support_price_unit=unit if price is not None else None,
            scheme_ends_on=scheme_ends_on,
        )
    ]
    if second_row is not None:
        rows.append(
            PlantRegimeRow(
                plant=read.plant,
                regime=regime,
                entry=2,
                first_day=second_row.first_day,
                licence_kind=second_row.licence_kind,
                seller=second_row.seller,
                seller_other=second_row.seller_other,
                scheme=second_row.scheme,
                scheme_ends_on=second_row.scheme_ends_on,
            )
        )
    PlantRegimeRow.objects.bulk_create(rows)


def _seed_day_data(
    read: SeriesReads,
    mapping: Any,
    offset: int,
    *,
    actual_mwh: int | float = 9,
    plan_mwh: int = 10,
    forecast_mwh: float | None = 10.0,
    ptf: Decimal = Decimal("2000"),
    smf: Decimal = Decimal("2500"),
    direction: str = BalanceDirection.SHORT,
    by_hour: dict[int, float] | None = None,
    curtailed_hour: int | None = None,
    skip_plan: bool = False,
    skip_smf: bool = False,
) -> date:
    day = local_day(offset)
    _seed_market_day(day, ptf=ptf, smf=smf, direction=direction, skip_smf=skip_smf)
    read.meter(offset, energy_mwh=actual_mwh, by_hour=by_hour)
    if curtailed_hour is not None:
        start = plan_day_start(read, offset) + curtailed_hour * HOUR
        existing_id = (
            ProductionObservation.objects.filter(plant=read.plant, starts_at=start)
            .values_list("pk", flat=True)
            .get()
        )
        res = read.client.post(
            read.path("production/changes"),
            {
                "configuration_id": read.plant.current_configuration_id,
                "unit": "MWh",
                "changes": [
                    {
                        "starts_at": start.isoformat(),
                        "ends_at": (start + HOUR).isoformat(),
                        "expected_revision_id": existing_id,
                        "action": "set",
                        "energy": actual_mwh,
                        "quality": ObservationQuality.CURTAILED,
                    }
                ],
            },
            content_type="application/json",
        )
        assert res.status_code in (200, 201), res.content
    if not skip_plan:
        official_day(read, mapping, offset, energy=dict.fromkeys(range(24), plan_mwh))
    if forecast_mwh is not None:
        slot = datetime.combine(day - timedelta(days=1), time(8, 40), MARKET_ZONE).astimezone(UTC)
        read.issue(offset, slot_at=slot, issued_at=slot, power_mw=forecast_mwh)
    return day


def test_parse_month_rejects_invalid_and_future_months() -> None:
    today = date(2026, 12, 27)
    assert parse_month(None, today) == (date(2026, 12, 1), date(2026, 12, 26), date(2026, 12, 31))
    assert parse_month("2026-11", today) == (
        date(2026, 11, 1),
        date(2026, 11, 30),
        date(2026, 11, 30),
    )
    assert parse_month(None, date(2027, 1, 1)) == (
        date(2026, 12, 1),
        date(2026, 12, 31),
        date(2026, 12, 31),
    )
    for bad in ("2026", "2026-13", "2026-00", "2019-12", "2027-01", "abcd-ef"):
        with pytest.raises(ValidationError):
            parse_month(bad, today)


def test_outage_marks_do_not_double_count_or_suppress_plan_cost(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read, seller=SellerKind.AGGREGATOR, scheme=SchemeKind.YEKDEM)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-40)

    # Day -1 (Nov 8): normal compared day (real zero at 10:00, curtailed at 11:00)
    d_normal = _seed_day_data(
        read,
        mapping,
        -1,
        actual_mwh=9,
        plan_mwh=10,
        forecast_mwh=9.5,
        by_hour={10: 0.0},
        curtailed_hour=11,
    )

    noon = local_day_bounds(d_normal, MARKET_ZONE.key)[0] + 12 * HOUR
    create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.FAULT,
        title="",
        notes="",
        starts_at=noon + timedelta(minutes=20),
        ends_at=noon + timedelta(minutes=21),
        effect=OutageEffect.GRID_LIMIT,
        grid_limit_mw=25,
        stations_out=[],
        available_dc_mw=None,
    )

    d_late_outage = _seed_day_data(read, mapping, -2, actual_mwh=5, plan_mwh=10, forecast_mwh=5.0)
    start_late, end_late = local_day_bounds(d_late_outage, MARKET_ZONE.key)
    late_inc = create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Late partial outage",
        notes="",
        starts_at=start_late,
        ends_at=end_late,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=40.0,
    )

    d_no_fc = _seed_day_data(read, mapping, -3, actual_mwh=8, plan_mwh=10, forecast_mwh=None)

    d_grid = _seed_day_data(read, mapping, -4, actual_mwh=6, plan_mwh=10, forecast_mwh=10.0)
    start_grid, end_grid = local_day_bounds(d_grid, MARKET_ZONE.key)
    create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.GRID,
        title="Grid outage",
        notes="",
        starts_at=start_grid,
        ends_at=end_grid,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=40.0,
    )

    d_timely = _seed_day_data(read, mapping, -5, actual_mwh=7, plan_mwh=8, forecast_mwh=7.5)
    start_timely, end_timely = local_day_bounds(d_timely, MARKET_ZONE.key)
    timely_inc = create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Timely partial outage",
        notes="",
        starts_at=start_timely,
        ends_at=end_timely,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=50.0,
    )
    before_gate = datetime.combine(
        d_timely - timedelta(days=1), time(8, 0), MARKET_ZONE
    ).astimezone(UTC)
    replace_rows(timely_inc.revisions, created_at=before_gate)

    d_late_price = _seed_day_data(
        read, mapping, -6, actual_mwh=9, plan_mwh=10, forecast_mwh=9.5, skip_smf=True
    )

    body = read.read("error-cost", month="2026-11")
    screen = read.read("error-cost", month="2026-11", whole_tl="true")
    assert "." not in screen["compared_plan"]["imbalance_tl"]
    assert body["month"] == "2026-11"
    assert body["is_partial_month"] is True
    assert body["has_fixed_support"] is True
    assert body["billing_segments"][0]["seller"] == "aggregator"

    by_day = {row["date"]: row for row in body["days"]}

    # Only the marked reading blocks both prices.
    normal_row = by_day[d_normal.isoformat()]
    assert normal_row["not_calculated_by_reason"] == {"curtailed": 1}
    assert normal_row["compared_hours"] == len(normal_row["hours"]) - 2
    [technical] = [h for h in normal_row["hours"] if h["outage"]]
    assert technical["group"] == "no_forecast"
    assert technical["plan_imbalance_tl"] is not None
    assert technical["forecast_energy_mwh"] is None
    zero_hour = next(
        h
        for h in normal_row["hours"]
        if datetime.fromisoformat(h["start"]).astimezone(MARKET_ZONE).hour == 10
    )
    assert zero_hour["group"] == "compared"
    assert zero_hour["actual_energy_mwh"] == 0.0

    late_row = by_day[d_late_outage.isoformat()]
    assert late_row["compared_hours"] == 0
    assert late_row["outage_hours"] == len(late_row["hours"])
    assert late_row["compared_plan"] is None
    assert late_row["compared_forecast"] is None
    assert late_row["no_forecast_plan"] is not None

    nofc_row = by_day[d_no_fc.isoformat()]
    assert nofc_row["compared_hours"] == 0
    assert nofc_row["no_forecast_hours"] == len(nofc_row["hours"])
    assert nofc_row["no_forecast_plan"] is not None

    grid_row = by_day[d_grid.isoformat()]
    assert grid_row["compared_hours"] == 0
    assert grid_row["not_calculated_by_reason"] == {"grid_outage": len(grid_row["hours"])}

    timely_row = by_day[d_timely.isoformat()]
    assert timely_row["no_forecast_hours"] == len(timely_row["hours"])
    assert timely_row["outage_hours"] == len(timely_row["hours"])

    late_price_row = by_day[d_late_price.isoformat()]
    assert late_price_row["compared_hours"] == 0
    assert late_price_row["not_calculated_by_reason"] == {
        "missing_price": len(late_price_row["hours"])
    }

    # Conservation invariant across the month
    total_hours = body["compared_hours"] + body["no_forecast_hours"] + body["not_calculated_hours"]
    assert total_hours == sum(
        d["compared_hours"] + d["no_forecast_hours"] + d["not_calculated_hours"]
        for d in body["days"]
    )
    assert sum(body["not_calculated_by_reason"].values()) == body["not_calculated_hours"]

    # Now mutate outages and verify dynamic recalculation on next opening:
    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=late_inc.pk,
        expected_revision=late_inc.revision,
        cancel=True,
    )
    timely_updated = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=timely_inc.pk,
        expected_revision=timely_inc.revision,
        kind=IncidentKind.INVERTER,
        title="Timely partial outage",
        notes="",
        starts_at=start_timely,
        ends_at=end_timely,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=30.0,
    )
    body_after_edit = read.read("error-cost", month="2026-11")
    after_by_day = {row["date"]: row for row in body_after_edit["days"]}
    assert after_by_day[d_late_outage.isoformat()]["compared_hours"] == len(late_row["hours"])
    assert after_by_day[d_timely.isoformat()]["compared_hours"] == 0
    assert after_by_day[d_timely.isoformat()]["outage_hours"] == len(timely_row["hours"])

    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=timely_updated.pk,
        expected_revision=timely_updated.revision,
        cancel=True,
    )
    body_after_cancel = read.read("error-cost", month="2026-11")
    cancel_by_day = {row["date"]: row for row in body_after_cancel["days"]}
    assert cancel_by_day[d_timely.isoformat()]["compared_hours"] == len(timely_row["hours"])
    assert cancel_by_day[d_timely.isoformat()]["outage_hours"] == 0


def test_meter_correction_rate_move_and_excel_match_screen_to_the_kurus(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _seed_licensed_regime(
        read,
        seller=SellerKind.SELF,
        first_day=date(2025, 1, 1),
        second_row=RegimeRow(
            entry=2,
            first_day=date(2026, 10, 15),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.AGGREGATOR,
            scheme=SchemeKind.MARKET,
        ),
    )
    config = read.plant.current_configuration
    assert config is not None
    conn = provider(read.system, read.plant)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-45)
    # Populate full October 2026 (completed month: Oct 1..31) with provisional EpiasSnapshot first
    oct_days = [date(2026, 10, d) for d in range(1, 32)]
    for day in oct_days:
        offset = (day - local_day(0)).days
        _seed_market_day(
            day, ptf=Decimal("2000"), smf=Decimal("2500"), direction=BalanceDirection.SHORT
        )
        acquisition((config, conn), EpiasSourceKind.REALTIME_GENERATION, day=day, values=["9"] * 24)
        official_day(read, mapping, offset, energy=dict.fromkeys(range(24), 10))
        slot = datetime.combine(day - timedelta(days=1), time(8, 40), MARKET_ZONE).astimezone(UTC)
        read.issue(offset, slot_at=slot, issued_at=slot, power_mw=9.5)

    before = read.read("error-cost", month="2026-10")
    assert before["is_partial_month"] is False
    assert before["production_basis"] == "provisional"
    assert len(before["billing_segments"]) == 2
    assert before["billing_segments"][0]["seller"] == "self"
    assert before["billing_segments"][1]["seller"] == "aggregator"
    assert before["billing_segments"][1]["from_day"] == "2026-10-15"

    # Correct meter to settlement injection with updated MWh (8 instead of 9) for all of October
    for day in oct_days:
        acquisition(
            (config, conn),
            EpiasSourceKind.SETTLEMENT_INJECTION,
            day=day,
            minute=5,
            values=["8"] * 24,
        )
    settled = read.read("error-cost", month="2026-10")
    assert settled["production_basis"] == "settled"
    assert Decimal(settled["compared_plan"]["imbalance_tl"]) > Decimal(
        before["compared_plan"]["imbalance_tl"]
    )

    # Move a rate mid-month (kupst.coefficient.licensed -> 0.06 from 2026-10-20)
    assert record(
        Entry(
            MarketDecision(
                first_day=date(2026, 10, 20),
                title="Mid-month test decision",
                gazette_url="https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
                article="Test 1",
                is_final=True,
                read_on=date(2026, 10, 20),
            ),
            {"kupst.coefficient.licensed": Decimal("0.06")},
        ),
        expected=revision(),
    )
    moved = read.read("error-cost", month="2026-10")
    assert Decimal(moved["compared_plan"]["kupst_tl"]) > Decimal(
        settled["compared_plan"]["kupst_tl"]
    )
    coeff_notes = [n for n in moved["rates_used"] if n["code"] == "kupst.coefficient.licensed"]
    assert len(coeff_notes) == 2
    assert coeff_notes[0]["to_day"] == "2026-10-19"
    assert coeff_notes[1]["from_day"] == "2026-10-20"
    assert moved["fault_surcharge_segments"] == [
        {
            "threshold": 30,
            "increase_percent": 60,
            "from_day": "2026-10-01",
            "to_day": "2026-10-19",
        },
        {
            "threshold": 30,
            "increase_percent": 33,
            "from_day": "2026-10-20",
            "to_day": "2026-10-31",
        },
    ]

    # Excel workbook matches JSON API to the exact kuruş and by the exact same groups
    export_response = read.client.get(read.path("error-cost/export"), {"month": "2026-10"})
    assert export_response.status_code == 200
    assert "spreadsheetml" in export_response["Content-Type"]
    wb = load_workbook(BytesIO(export_response.content), data_only=True)
    assert len(wb.sheetnames) == 3
    about_oct = {str(row[0]): row[1] for row in wb["About"].iter_rows(min_row=2, values_only=True)}
    assert "2026-10-01" in str(about_oct["Fault entries"])
    assert "60%" in str(about_oct["Fault entries"])
    assert "2026-10-20" in str(about_oct["Fault entries"])
    assert "33%" in str(about_oct["Fault entries"])

    days_ws = wb.worksheets[0]
    days_headers = [cell.value for cell in days_ws[1]]
    days_rows = list(days_ws.iter_rows(min_row=2, values_only=True))
    assert len(days_rows) == 31
    idx_cmp_h = days_headers.index("Compared hours")
    idx_plan_imb = days_headers.index("KGÜP imbalance (TL)")
    idx_fc_imb = days_headers.index("Forecast imbalance (TL)")
    idx_plan_kupst = days_headers.index("KGÜP KÜPST (TL)")
    idx_fc_kupst = days_headers.index("Forecast KÜPST (TL)")
    assert sum(int(str(row[idx_cmp_h])) for row in days_rows) == moved["compared_hours"]
    assert quantize_kurus(
        sum((Decimal(str(row[idx_plan_imb])) for row in days_rows), Decimal(0))
    ) == Decimal(moved["compared_plan"]["imbalance_tl"])
    assert quantize_kurus(
        sum((Decimal(str(row[idx_fc_imb])) for row in days_rows), Decimal(0))
    ) == Decimal(moved["compared_forecast"]["imbalance_tl"])
    assert quantize_kurus(
        sum((Decimal(str(row[idx_plan_kupst])) for row in days_rows), Decimal(0))
    ) == Decimal(moved["compared_plan"]["kupst_tl"])
    assert quantize_kurus(
        sum((Decimal(str(row[idx_fc_kupst])) for row in days_rows), Decimal(0))
    ) == Decimal(moved["compared_forecast"]["kupst_tl"])

    hours_ws = wb.worksheets[1]
    hours_rows = list(hours_ws.iter_rows(min_row=2, values_only=True))
    assert len(hours_rows) == sum(len(d["hours"]) for d in moved["days"])


def test_query_count_same_for_one_day_and_full_month_and_route_is_fast(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-45)
    # Full October (31 days) and 1-day November (if today is Nov 2)
    for day_num in range(1, 32):
        day = date(2026, 10, day_num)
        _seed_day_data(read, mapping, (day - local_day(0)).days, actual_mwh=9, plan_mwh=10)
    nov1 = date(2026, 11, 1)
    _seed_day_data(read, mapping, (nov1 - local_day(0)).days, actual_mwh=9, plan_mwh=10)
    # Add one incident so both months exercise the incident branch identically.
    s_oct, e_oct = local_day_bounds(date(2026, 10, 5), MARKET_ZONE.key)
    create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="One outage",
        notes="",
        starts_at=s_oct,
        ends_at=e_oct,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=50.0,
    )

    monkeypatch.setattr(
        "pyracast.plants.error_cost_month.timezone.now",
        lambda: datetime(2026, 11, 2, 10, tzinfo=UTC),
    )
    # Warm up session/cache once before comparing exact query counts for 1 day vs 31 days.
    _publish_final(nov1, 9)
    _publish_final(date(2026, 10, 31), 9)
    assert read.client.get(read.path("error-cost"), {"month": "2026-11"}).status_code == 200
    with CaptureQueriesContext(connection) as one_day_queries:
        res_one = read.client.get(read.path("error-cost"), {"month": "2026-11"})
    assert res_one.status_code == 200
    assert len(res_one.json()["days"]) == 1

    t0 = perf_counter()
    with CaptureQueriesContext(connection) as full_month_queries:
        res_month = read.client.get(read.path("error-cost"), {"month": "2026-10"})
    elapsed = perf_counter() - t0
    assert res_month.status_code == 200
    assert len(res_month.json()["days"]) == 31
    assert len(full_month_queries) == len(one_day_queries)
    assert elapsed < 3.0


def test_tenancy_viewer_access_and_ineligible_plants(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-15)
    _seed_day_data(read, mapping, -1)

    # Workspace viewer (non-admin member) CAN read both routes
    viewer = User.objects.create_user(username="viewer@example.com", email="viewer@example.com")
    Membership.objects.create(user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer)
    assert viewer_client.get(read.path("error-cost"), {"month": "2026-11"}).status_code == 200
    assert (
        viewer_client.get(read.path("error-cost/export"), {"month": "2026-11"}).status_code == 200
    )

    # Another workspace's member CANNOT access either route
    other = make_system(label="other-tenant")
    other_client = Client()
    other_client.force_login(other.member)
    assert other_client.get(read.path("error-cost"), {"month": "2026-11"}).status_code == 403
    assert other_client.get(read.path("error-cost/export"), {"month": "2026-11"}).status_code == 403

    # Storage on record -> 404 on both routes
    enrol_capacity(
        read.plant,
        read.system.admin,
        NOW,
        (
            CapacityRow(
                entry=1,
                first_day=date(2025, 1, 1),
                export_limit_mw=76,
                dc_capacity_mw=92,
                storage=StorageSpec(present=True, power_mw=10, energy_mwh=20),
            ),
        ),
    )
    assert read.client.get(read.path("error-cost"), {"month": "2026-11"}).status_code == 404
    assert read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).status_code == 404

    # Remove storage, switch to unlicensed -> 404 on both routes
    enrol_capacity(
        read.plant,
        read.system.admin,
        NOW,
        (CapacityRow(entry=1, first_day=date(2025, 1, 1), export_limit_mw=76, dc_capacity_mw=92),),
    )
    from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin

    PlantRegimeRow.objects.filter(regime__plant=read.plant).delete()
    PlantRegime.objects.filter(plant=read.plant).delete()
    unlicensed = PlantRegime.objects.create(
        plant=read.plant,
        revision=1,
        origin=RegimeOrigin.WORKSPACE,
        recorded_at=NOW,
        actor=read.system.member,
    )
    PlantRegimeRow.objects.create(
        plant=read.plant,
        regime=unlicensed,
        entry=1,
        first_day=date(2025, 1, 1),
        licence_kind=LicenceKind.UNLICENSED,
        seller=SellerKind.INCUMBENT_SUPPLIER,
    )
    assert read.client.get(read.path("error-cost"), {"month": "2026-11"}).status_code == 404
    assert read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).status_code == 404


@pytest.mark.parametrize(
    ("forecast", "ptf", "reason"),
    [(True, 7500, None), (False, 8000, "price_out_of_range")],
)
def test_unpublished_january_prices_the_open_hour_and_keeps_the_price_gap(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    forecast: bool,
    ptf: int,
    reason: str | None,
) -> None:
    from pyracast.metering.models import OfficialScheduleJob
    from tests.support.job_states import await_official_schedule_publication

    read = series_reads
    _seed_licensed_regime(read)
    now = datetime(2027, 1, 3, 10, tzinfo=UTC)
    monkeypatch.setattr("pyracast.plants.error_cost_month.timezone.now", lambda: now)
    day = date(2027, 1, 1)
    offset = (day - local_day(0)).days
    _seed_market_day(day, ptf=Decimal(ptf), smf=Decimal(6000), direction=BalanceDirection.SURPLUS)
    read.meter(offset, energy_mwh=7)
    if forecast:
        slot = datetime.combine(date(2026, 12, 31), time(8, 40), MARKET_ZONE).astimezone(UTC)
        read.issue(offset, slot_at=slot, issued_at=slot, power_mw=8)
    job = OfficialScheduleJob.objects.create(
        mapping=official_mapping(read, MeasurementBasis.AC_GENERATION, first_offset=offset - 5),
        target_date=day,
        available_at=datetime.combine(day, time(16), MARKET_ZONE).astimezone(UTC),
    )
    await_official_schedule_publication(job, now=now, partial=False, competing=(), expect_next=None)
    body = read.read("error-cost", month="2027-01")
    hours = body["days"][0]["hours"]
    assert hours
    assert all(hour["reason"] == reason for hour in hours)
    assert body["plan_mode"] == "unpublished_2027"
    assert body["compared_hours"] == (len(hours) if forecast else 0)
    assert body["compared_forecast_imbalance_open"] is forecast
    assert body["compared_plan_imbalance_open"] is False
    if not forecast:
        assert body["compared_forecast"] is None
    else:
        assert hours[0]["forecast_kupst_tl"] == "135.00"
        assert (hours[0]["forecast_imbalance_tl"], hours[0]["imbalance_open"]) == ("611.25", True)
        response = read.client.get(read.path("error-cost/export"), {"month": "2027-01"})
        sheet = load_workbook(BytesIO(response.content), data_only=True).worksheets[1]
        assert any("Not final" in row and 611.25 in row for row in sheet.values)


def test_2027_non_final_unpublished_plan_and_2028_quarter_hour(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.metering.models import OfficialScheduleJob
    from pyracast.plants import error_cost_month, performance

    read = series_reads
    _seed_licensed_regime(read)

    fake_2027 = datetime(2027, 1, 4, 10, tzinfo=UTC)
    monkeypatch.setattr("pyracast.plants.error_cost_month.timezone.now", lambda: fake_2027)
    monkeypatch.setattr("pyracast.plants.performance.timezone.now", lambda: fake_2027)
    jan1 = date(2027, 1, 1)
    _seed_market_day(jan1, ptf=Decimal("2000"), smf=Decimal("2500"))
    start_jan1 = local_day_bounds(jan1, MARKET_ZONE.key)[0]
    read.meter((jan1 - local_day(0)).days, energy_mwh=9)
    slot = datetime.combine(date(2026, 12, 31), time(8, 40), MARKET_ZONE).astimezone(UTC)
    read.issue((jan1 - local_day(0)).days, slot_at=slot, issued_at=slot, power_mw=10.0)

    # Delayed/missing 2027 plan WITHOUT nonpublication evidence must NOT claim unpublished!
    delayed = read.client.get(read.path("error-cost"), {"month": "2027-01"})
    assert delayed.status_code == 200
    assert delayed.json()["plan_mode"] == "no_plan"
    assert delayed.json()["compared_hours"] == 0

    # Record explicit EPİAŞ nonpublication evidence -> standalone unpublished_2027
    from tests.support.job_states import await_official_schedule_publication

    bad_mapping = official_mapping(
        read, MeasurementBasis.AC_GENERATION, first_offset=(jan1 - local_day(0)).days - 5
    )
    unpub_job = OfficialScheduleJob.objects.create(
        mapping=bad_mapping,
        target_date=jan1,
        available_at=datetime.combine(jan1, time(16, 0), MARKET_ZONE).astimezone(UTC),
    )
    await_official_schedule_publication(
        unpub_job, now=fake_2027, partial=False, competing=(), expect_next=None
    )
    jan2 = date(2027, 1, 2)
    jan2_job = OfficialScheduleJob.objects.create(
        mapping=bad_mapping,
        target_date=jan2,
        available_at=datetime.combine(jan2, time(16, 0), MARKET_ZONE).astimezone(UTC),
    )
    await_official_schedule_publication(
        jan2_job, now=fake_2027, partial=False, competing=(), expect_next=None
    )
    _seed_market_day(jan2, ptf=Decimal("2000"), smf=Decimal("2500"))
    read.meter((jan2 - local_day(0)).days, energy_mwh=9)
    res_2027 = read.client.get(read.path("error-cost"), {"month": "2027-01"})
    assert res_2027.status_code == 200
    body_2027 = res_2027.json()
    assert body_2027["plan_mode"] == "unpublished_2027"
    assert body_2027["compared_forecast_imbalance_open"] is False
    assert body_2027["compared_plan"] is None
    assert body_2027["compared_forecast"] is not None
    assert body_2027["compared_difference"] is None
    unpriced = next(row for row in body_2027["days"] if row["date"] == jan2.isoformat())
    assert body_2027["no_forecast_hours"] == unpriced["no_forecast_hours"] == 11
    assert body_2027["no_forecast_plan"] is None
    assert body_2027["excluded_billing"] == []
    assert body_2027["excluded_basis"] == unpriced["excluded_basis"] == "none"

    for language, title, hours, warning in (
        (
            "en",
            "No-forecast hours",
            "11 hours",
            "First plans are not published for this period.",
        ),
        (
            "tr",
            "Tahmini olmayan saatler",
            "11 saat",
            "Bu dönem için ilk plan yay\u0131mlanm\u0131yor.",
        ),
    ):
        response = read.client.get(
            read.path("error-cost/export"),
            {"month": "2027-01"},
            headers={"Accept-Language": language},
        )
        assert response.status_code == 200
        book = load_workbook(BytesIO(response.content))
        try:
            facts = {str(row[0]): row[1] for row in book.worksheets[-1].values}
            assert warning in str(facts)
            assert facts.get(title) == hours
            assert "KGÜP" not in str(facts)
            assert "Plan only" not in str(facts)
        finally:
            book.close()

    _publish_final(jan1, 8, fake_2027)
    assert (
        read.client.get(read.path("error-cost"), {"month": "2027-01"}).content == res_2027.content
    )

    # Published 2027 plan with incompatible measurement basis must NOT claim unpublished!
    official_day(read, bad_mapping, (jan1 - local_day(0)).days, energy=dict.fromkeys(range(24), 10))
    mismatched = read.client.get(read.path("error-cost"), {"month": "2027-01"})
    assert mismatched.status_code == 200
    assert mismatched.json()["plan_mode"] == "no_plan"
    assert mismatched.json()["compared_hours"] == 0

    # 2028-01: quarter-hour balancing stops both sums
    monkeypatch.setattr(error_cost_month, "plant_today", lambda _plant, _now: date(2028, 1, 3))
    monkeypatch.setattr(performance, "plant_today", lambda _plant, _now: date(2028, 1, 3))
    res_2028 = read.client.get(read.path("error-cost"), {"month": "2028-01"})
    assert res_2028.status_code == 200
    body_2028 = res_2028.json()
    assert body_2028["quarter_hour_unsupported"] is True
    assert body_2028["compared_plan"] is None
    assert body_2028["compared_forecast"] is None
    assert start_jan1.tzinfo is not None


def test_clock_change_hours_keyed_by_utc_start_do_not_collide() -> None:
    """Two repeated wall-clock hours on a DST fallback day have distinct UTC starts."""
    berlin = ZoneInfo("Europe/Berlin")
    first_02 = datetime(2026, 10, 25, 2, 0, tzinfo=berlin, fold=0).astimezone(UTC)
    second_02 = datetime(2026, 10, 25, 2, 0, tzinfo=berlin, fold=1).astimezone(UTC)
    assert first_02 != second_02

    day_rates = ErrorCostDayRates(
        quarter_hour=False,
        formula="stepped",
        imbalance_terms={
            Direction.SHORT: STEPPED_2026_SHORT,
            Direction.SURPLUS: STEPPED_2026_SURPLUS,
            Direction.BALANCED: STEPPED_2026_BALANCED,
        },
        deviation_terms=DEV_2026,
        many_faults_threshold=30,
        many_faults_coefficient=Decimal("0.08"),
        used_rules=(),
    )
    prices = {
        first_02: MarketHourPrice(Decimal("2000"), Decimal("2500"), Direction.SHORT),
        second_02: MarketHourPrice(Decimal("1000"), Decimal("1500"), Direction.SHORT),
    }
    row_a = _classify_hour(
        ComparedInterval(
            first_02,
            first_02 + HOUR,
            Decimal("9"),
            Decimal("10"),
            Decimal("10"),
            None,
            None,
            None,
            False,
            False,
            False,
            True,
        ),
        eligible=True,
        day_rates=day_rates,
        market_price=prices[first_02],
        standalone_2027=False,
        final_mwh={first_02: Decimal(0), second_02: Decimal(8)},
    )
    row_b = _classify_hour(
        ComparedInterval(
            second_02,
            second_02 + HOUR,
            Decimal("9"),
            Decimal("10"),
            Decimal("10"),
            None,
            None,
            None,
            False,
            False,
            False,
            True,
        ),
        eligible=True,
        day_rates=day_rates,
        market_price=prices[second_02],
        standalone_2027=False,
        final_mwh={first_02: Decimal(0), second_02: Decimal(8)},
    )
    assert row_a.start != row_b.start
    assert row_a.plan_kupst_tl == Decimal("1125")
    assert row_b.plan_kupst_tl == Decimal("27")
    assert row_a.plan_imbalance_tl == Decimal("650")
    assert row_b.plan_imbalance_tl == Decimal("590")


@pytest.mark.django_db
def test_market_rates_missing_day_and_tolerance_lookup() -> None:
    from pyracast.market_rules.rates import day_rates, licensed_tolerance
    from pyracast.market_rules.register import history, timeline

    lines = timeline(history())
    missing = day_rates(lines, date(2024, 1, 1))
    assert missing.complete is False
    assert missing.quarter_hour is False
    assert missing.imbalance_terms is None
    assert missing.deviation_terms is None
    assert missing.used_entries == {}

    with pytest.raises(LookupError, match=r"kupst\.tolerance\.licensed missing on 2024-01-01"):
        licensed_tolerance(lines, date(2024, 1, 1))


def test_classify_hour_quarter_hour_missing_rates_and_missing_plan() -> None:
    start = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
    interval = ComparedInterval(
        start,
        start + HOUR,
        Decimal("9"),
        Decimal("10"),
        None,
        None,
        None,
        None,
        False,
        False,
        False,
        True,
    )
    qh = ErrorCostDayRates(True, None, None, None, None, None, ())
    assert (
        _classify_hour(
            interval,
            eligible=True,
            day_rates=qh,
            market_price=None,
            standalone_2027=False,
        ).reason
        == "quarter_hour"
    )
    missing_rates = ErrorCostDayRates(False, None, None, None, None, None, ())
    assert (
        _classify_hour(
            interval,
            eligible=True,
            day_rates=missing_rates,
            market_price=None,
            standalone_2027=False,
        ).reason
        == "rate_missing"
    )
    complete = ErrorCostDayRates(
        False,
        "stepped",
        {
            Direction.SHORT: STEPPED_2026_SHORT,
            Direction.SURPLUS: STEPPED_2026_SURPLUS,
            Direction.BALANCED: STEPPED_2026_BALANCED,
        },
        DEV_2026,
        30,
        Decimal("0.08"),
        (),
    )
    assert (
        _classify_hour(
            interval,
            eligible=True,
            day_rates=complete,
            market_price=MarketHourPrice(Decimal("2000"), Decimal("2500"), Direction.SHORT),
            standalone_2027=False,
        ).reason
        == "missing_plan"
    )


@pytest.mark.django_db(transaction=True)
def test_non_turkey_timezone_refused_and_workbook_variants(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from dataclasses import replace

    import openpyxl

    from pyracast.market_rules.error_cost_reads import read_day_rates, read_market_prices
    from pyracast.market_rules.support_prices import support_prices
    from pyracast.method_forecasts.forecast_update_scope import due_call_keys
    from pyracast.plants import error_cost_month, performance
    from pyracast.plants.api import (
        OFFICIAL_PLAN_READ,
        _read_plan_publication,
    )
    from pyracast.plants.error_cost_month import _eligible_on, plant_month_error_cost
    from pyracast.plants.error_cost_workbook import error_cost_workbook
    from pyracast.plants.models import PlantRegime, PlantRegimeRow, RegimeOrigin

    def _about_rows(wb: Any) -> list[tuple[str, Any]]:
        return [(str(row[0]), row[1]) for row in wb["About"].iter_rows(min_row=2, values_only=True)]

    def _about_map(wb: Any) -> dict[str, Any]:
        return dict(_about_rows(wb))

    assert _eligible_on("Europe/Berlin", (), (), date(2026, 11, 1)) is False

    read = series_reads
    # Other seller + split billing + workbook variants
    regime = PlantRegime.objects.create(
        plant=read.plant,
        revision=1,
        origin=RegimeOrigin.WORKSPACE,
        recorded_at=NOW,
        actor=read.system.member,
    )
    PlantRegimeRow.objects.create(
        regime=regime,
        plant=read.plant,
        entry=1,
        first_day=date(2024, 1, 1),
        licence_kind=LicenceKind.LICENSED,
        seller=SellerKind.OTHER,
        seller_other="Custom Desk",
        scheme=None,
        field_sources={},
    )
    # 2024-06 before market rules: rates_missing_all JSON and Excel
    r_2024 = read.client.get(read.path("error-cost"), {"month": "2024-06"})
    assert r_2024.status_code == 200
    assert r_2024.json()["rates_missing_all"] is True
    assert r_2024.json()["billing_segments"][0]["seller"] == "other"
    wb_2024 = openpyxl.load_workbook(
        io.BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2024-06"}).content),
        data_only=True,
    )
    about_2024 = _about_map(wb_2024)
    assert "not been announced" in str(about_2024["Status"])
    assert "depends on your contract" in str(about_2024["Who is billed"])

    # Aggregator seller + paired month with outage, no_forecast, missing_price, and compared hours
    agg_regime = PlantRegime.objects.create(
        plant=read.plant,
        revision=2,
        origin=RegimeOrigin.WORKSPACE,
        recorded_at=NOW,
        actor=read.system.member,
    )
    PlantRegimeRow.objects.create(
        regime=agg_regime,
        plant=read.plant,
        entry=1,
        first_day=date(2026, 1, 1),
        licence_kind=LicenceKind.LICENSED,
        seller=SellerKind.AGGREGATOR,
        scheme="yekdem",
        scheme_ends_on=date(2030, 12, 31),
        field_sources={},
    )
    PlantRegimeRow.objects.create(
        regime=agg_regime,
        plant=read.plant,
        entry=2,
        first_day=date(2027, 1, 2),
        licence_kind=LicenceKind.LICENSED,
        seller=SellerKind.OTHER,
        seller_other="Custom Desk",
        scheme=None,
        field_sources={},
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-40)
    nov2 = _seed_day_data(read, mapping, -7, actual_mwh=9, plan_mwh=10, forecast_mwh=9.5)
    _seed_day_data(read, mapping, -6, actual_mwh=9, plan_mwh=10, forecast_mwh=None)
    nov4 = _seed_day_data(
        read, mapping, -5, actual_mwh=9, plan_mwh=10, forecast_mwh=9.5, skip_smf=True
    )
    nov4_start, nov4_end = local_day_bounds(nov4, MARKET_ZONE.key)
    SystemDirection.objects.filter(starts_at__gte=nov4_start, starts_at__lt=nov4_end).delete()
    # Full outage on nov2, no forecast on nov3 (-6), missing price on nov4 (-5)
    nov2_start, nov2_end = local_day_bounds(nov2, MARKET_ZONE.key)
    create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Full outage Nov 2",
        notes="",
        starts_at=nov2_start,
        ends_at=nov2_end,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    wb_nov = openpyxl.load_workbook(
        io.BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).content),
        data_only=True,
    )
    about_nov = _about_map(wb_nov)
    assert about_nov["Outage hours"] == "11 hours"
    assert about_nov["Plan only without a forecast"] == "11 hours"
    for heading in ("No-forecast plan imbalance (TL)", "No-forecast plan KÜPST (TL)"):
        assert isinstance(about_nov[heading], int | float)
    assert "aggregator" in str(about_nov["Who is billed"])
    assert "Not calculated" in about_nov

    # 2027-01: empty month (standalone -> no_plan fallback), then confirmed unpublished + export
    from pyracast.metering.models import OfficialScheduleJob
    from tests.support.job_states import await_official_schedule_publication

    fake_2027 = datetime(2027, 1, 5, 10, tzinfo=UTC)
    monkeypatch.setattr("pyracast.plants.error_cost_month.timezone.now", lambda: fake_2027)
    monkeypatch.setattr("pyracast.plants.performance.timezone.now", lambda: fake_2027)
    jan1 = date(2027, 1, 1)
    jan2 = date(2027, 1, 2)
    jan3 = date(2027, 1, 3)
    for d in (jan1, jan2, jan3):
        unpub_job = OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=d,
            available_at=datetime.combine(d, time(16, 0), MARKET_ZONE).astimezone(UTC),
        )
        await_official_schedule_publication(
            unpub_job, now=fake_2027, partial=False, competing=(), expect_next=None
        )
    # Only jan2 metered without forecast -> standalone_2027 re-runs in paired mode (no_plan)
    _seed_market_day(jan2, ptf=Decimal("2000"), smf=Decimal("2500"))
    read.meter((jan2 - local_day(0)).days, energy_mwh=9)
    r_2027_empty = read.client.get(read.path("error-cost"), {"month": "2027-01"})
    assert r_2027_empty.status_code == 200
    assert r_2027_empty.json()["plan_mode"] == "no_plan"

    for d in (jan1, jan3):
        _seed_market_day(d, ptf=Decimal("2000"), smf=Decimal("2500"))
        read.meter((d - local_day(0)).days, energy_mwh=9)
    # Forecast on jan1, outage on jan2, no forecast on jan3
    retro_slot = datetime.combine(date(2026, 12, 31), time(8, 40), MARKET_ZONE).astimezone(UTC)
    read.issue(
        (jan1 - local_day(0)).days,
        slot_at=retro_slot,
        issued_at=retro_slot,
        power_mw=10.0,
    )
    jan2_start, jan2_end = local_day_bounds(jan2, MARKET_ZONE.key)
    create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Full outage Jan 2",
        notes="",
        starts_at=jan2_start,
        ends_at=jan2_end,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    wb_2027 = openpyxl.load_workbook(
        io.BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2027-01"}).content),
        data_only=True,
    )
    about_2027_rows = _about_rows(wb_2027)
    about_2027 = dict(about_2027_rows)
    assert not any("not final" in f"{k} {v}".lower() for k, v in about_2027_rows)
    assert "KGÜP imbalance (TL)" not in about_2027
    assert "Forecast imbalance (TL)" in about_2027

    # Workbook formatting when days are marked calculated afterwards
    res_2027 = plant_month_error_cost(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        month="2027-01",
        official_plan_read=OFFICIAL_PLAN_READ,
        final_plan_read=deviation_plans,
        pending_calls=due_call_keys,
        market_prices_read=read_market_prices,
        day_rates_read=read_day_rates,
        support_prices_read=support_prices,
        plan_publication_read=_read_plan_publication,
    )
    after_res = replace(
        res_2027,
        calculated_afterwards_days=res_2027.compared_days,
        days=tuple(replace(d, forecast_calculated_afterwards=True) for d in res_2027.days),
    )
    wb_after = openpyxl.load_workbook(io.BytesIO(error_cost_workbook(after_res)), data_only=True)
    about_after = _about_map(wb_after)
    assert "Model forecast." in str(about_after["Forecast note"])
    assert "What would our model have forecast that day?" in str(about_after["Forecast note"])

    mixed_res = replace(res_2027, compared_days=20, calculated_afterwards_days=12)
    wb_mixed_en = openpyxl.load_workbook(io.BytesIO(error_cost_workbook(mixed_res)), data_only=True)
    assert (
        str(_about_map(wb_mixed_en)["Forecast note"])
        == "Model forecast on 12 days, KGÜP forecast on the rest. "
        "What would our model have forecast that day? "
        "Calculated with the previous day's weather forecasts."
    )
    with translation.override("tr"):
        wb_mixed_tr = openpyxl.load_workbook(
            io.BytesIO(error_cost_workbook(mixed_res)), data_only=True
        )
    about_mixed_tr: dict[str, Any] = {
        str(row[0]): row[1] for row in wb_mixed_tr["Bilgi"].iter_rows(min_row=2, values_only=True)
    }
    assert (
        str(about_mixed_tr["Tahmin notu"]) == "12 günde model tahmini, kalanında KGÜP tahmini. "  # noqa: RUF001 -- Turkish copy.
        "Modelimiz o gün çalışsaydı ne tahmin ederdi? "  # noqa: RUF001 -- Turkish copy.
        "Bir gün önceki hava tahminleriyle hesaplandı."  # noqa: RUF001 -- Turkish copy.
    )

    # Plan-only hours without a forecast keep their own open mark.
    plan_only_res = replace(
        res_2027,
        no_forecast_hours=1,
        no_forecast_plan=CostPair(Decimal("611.25"), Decimal("75.00")),
        no_forecast_imbalance_open=True,
    )
    wb_plan_only = openpyxl.load_workbook(
        io.BytesIO(error_cost_workbook(plan_only_res)), data_only=True
    )
    assert _about_map(wb_plan_only)["No-forecast imbalance"] == "Not final"

    unpriced_model_res = replace(
        res_2027,
        compared_hours=0,
        compared_days=0,
        calculated_afterwards_days=0,
        days=tuple(replace(d, forecast_calculated_afterwards=True) for d in res_2027.days),
    )
    wb_unpriced = openpyxl.load_workbook(
        io.BytesIO(error_cost_workbook(unpriced_model_res)), data_only=True
    )
    assert (
        str(_about_map(wb_unpriced)["Model forecast"])
        == "What would our model have forecast that day? "
        "Calculated with the previous day's weather forecasts."
    )

    # 2028-01 export (quarter-hour unsupported)
    monkeypatch.setattr(error_cost_month, "plant_today", lambda _plant, _now: date(2028, 1, 3))
    monkeypatch.setattr(performance, "plant_today", lambda _plant, _now: date(2028, 1, 3))
    wb_2028 = openpyxl.load_workbook(
        io.BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2028-01"}).content),
        data_only=True,
    )
    about_2028 = _about_map(wb_2028)
    assert "not available yet" in str(about_2028["Status"])
    assert "Fault entries" not in about_2028


@pytest.mark.django_db(transaction=True)
def test_cancelled_loss_without_whole_day_keeps_only_plan_cost_until_replaced(
    series_reads: SeriesReads,
) -> None:
    """Finding 1: cancelling a late outage before forecast replacement must not create a saving."""
    from pyracast.incidents.models import IncidentRevision
    from pyracast.plants.models import MethodIssue
    from tests.support.invariants import stored_again
    from tests.support.updated_forecast_mail import lowered_version

    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-40)

    day = _seed_day_data(read, mapping, -2, actual_mwh=5, plan_mwh=10, forecast_mwh=5.0)
    day_start, day_end = local_day_bounds(day, MARKET_ZONE.key)
    late_inc = create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Late outage",
        notes="",
        starts_at=day_start,
        ends_at=day_end,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=40.0,
    )
    late_rev_id = IncidentRevision.objects.get(incident=late_inc, revision=1).pk
    issue = MethodIssue.objects.get(plant=read.plant, target_date=day)
    issue = stored_again(issue, inputs={**issue.inputs, "incident_revision_ids": [late_rev_id]})

    day_v = _seed_day_data(read, mapping, -3, actual_mwh=5, plan_mwh=10, forecast_mwh=5.0)
    day_v_start, day_v_end = local_day_bounds(day_v, MARKET_ZONE.key)
    late_inc_v = create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Late version outage",
        notes="",
        starts_at=day_v_start,
        ends_at=day_v_end,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=40.0,
    )
    issue_v = MethodIssue.objects.get(plant=read.plant, target_date=day_v)
    lowered_version(
        issue_v,
        datetime.combine(day_v - timedelta(days=1), time(8, 50), MARKET_ZONE).astimezone(UTC),
        outages=(late_inc_v,),
    )

    # Cancel both late outages BEFORE replacement forecasts run -> now == before == empty
    for inc in (late_inc, late_inc_v):
        finish_incident(
            WorkspaceMember(read.system.member),
            read.system.tenant.pk,
            read.system.region.pk,
            read.plant.pk,
            incident_id=inc.pk,
            expected_revision=inc.revision,
            cancel=True,
        )

    body = read.read("error-cost", month="2026-11")
    by_day = {d["date"]: d for d in body["days"]}
    for target in (day, day_v):
        day_row = by_day[target.isoformat()]
        assert day_row["no_forecast_hours"] == len(day_row["hours"])
        assert day_row["outage_hours"] == 0
        assert all(h["forecast_energy_mwh"] is None for h in day_row["hours"])
    assert body["compared_difference"] is None

    # Once replacement forecast clears incident_revision_ids -> hours move back to compared
    stored_again(issue, inputs={**issue.inputs, "incident_revision_ids": []})
    replaced = read.read("error-cost", month="2026-11")
    replaced_row = next(d for d in replaced["days"] if d["date"] == day.isoformat())
    assert replaced_row["compared_hours"] == len(replaced_row["hours"])
    assert replaced_row["outage_hours"] == 0


@pytest.mark.django_db(transaction=True)
def test_month_without_forecasts_still_excludes_rejected_false_zeros_and_keeps_full_stop(
    series_reads: SeriesReads,
) -> None:
    """Finding 2: ranges without any forecast must keep false-zero refusals and outage overlays."""
    from pyracast.incidents.candidates import RejectCandidate, review_candidate
    from pyracast.incidents.models import StopDecision
    from tests.support.stop_questions import asked_stop

    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-40)

    # Day -1 (Nov 8): zero forecasts in the whole month; 3 hours with operator-rejected false zeros
    d_fz = _seed_day_data(
        read,
        mapping,
        -1,
        actual_mwh=10,
        plan_mwh=10,
        forecast_mwh=None,
        by_hour={10: 0.0, 11: 0.0, 12: 0.0},
    )
    h10 = plan_day_start(read, -1) + 10 * HOUR
    card = asked_stop(read.plant, h10, h10 + 3 * HOUR)
    review_candidate(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        candidate_id=card.pk,
        expected_revision=card.revision,
        decision=RejectCandidate(""),
    )
    StopDecision.objects.filter(candidate=card).update(still_standing=False)

    d_stop = _seed_day_data(read, mapping, -2, actual_mwh=0, plan_mwh=10, forecast_mwh=None)
    stop_start, stop_end = local_day_bounds(d_stop, MARKET_ZONE.key)
    stop_inc = create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Timely full stop",
        notes="",
        starts_at=stop_start,
        ends_at=stop_end,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    from pyracast.incidents.models import IncidentRevision

    early_time = datetime.combine(d_stop - timedelta(days=1), time(8, 0), MARKET_ZONE).astimezone(
        UTC
    )
    replace_rows(IncidentRevision.objects.filter(incident=stop_inc), created_at=early_time)

    body = read.read("error-cost", month="2026-11")
    by_day = {d["date"]: d for d in body["days"]}
    fz_row = by_day[d_fz.isoformat()]
    # The 3 rejected false zeros are missing_output, NOT charged against the plan!
    assert fz_row["not_calculated_by_reason"].get("missing_output") == 3
    assert Decimal(fz_row["no_forecast_plan"]["imbalance_tl"]) == Decimal("0.00")
    assert Decimal(fz_row["no_forecast_plan"]["kupst_tl"]) == Decimal("0.00")

    stop_row = by_day[d_stop.isoformat()]
    assert stop_row["outage_hours"] == len(stop_row["hours"])
    assert stop_row["no_forecast_hours"] == len(stop_row["hours"])


@pytest.mark.django_db(transaction=True)
def test_unrelated_ended_direction_rate_does_not_suppress_valid_hours(
    series_reads: SeriesReads,
) -> None:
    """Finding 4: ending imbalance.l.surplus must not turn system-short hours into rate_missing."""
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-40)

    d_short = _seed_day_data(
        read,
        mapping,
        -2,
        actual_mwh=9,
        plan_mwh=10,
        forecast_mwh=9.5,
        direction=BalanceDirection.SHORT,
    )
    d_surplus = _seed_day_data(
        read,
        mapping,
        -1,
        actual_mwh=9,
        plan_mwh=10,
        forecast_mwh=9.5,
        direction=BalanceDirection.SURPLUS,
    )
    assert record(
        Entry(
            MarketDecision(
                first_day=date(2026, 11, 1),
                title="End surplus discount only",
                gazette_url="https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
                article="Test 4",
                is_final=True,
                read_on=d_short,
            ),
            {"imbalance.l.surplus": None},
        ),
        expected=revision(),
    )

    body = read.read("error-cost", month="2026-11")
    assert body["rates_missing_all"] is False
    by_day = {d["date"]: d for d in body["days"]}
    short_row = by_day[d_short.isoformat()]
    assert short_row["compared_hours"] == len(short_row["hours"])
    assert Decimal(short_row["compared_plan"]["imbalance_tl"]) > Decimal(0)

    surplus_row = by_day[d_surplus.isoformat()]
    assert surplus_row["compared_hours"] == 0
    assert surplus_row["not_calculated_by_reason"].get("rate_missing") == len(surplus_row["hours"])


@pytest.mark.django_db(transaction=True)
def test_manual_readings_never_claim_settlement_output_and_exact_diff_rounding(
    series_reads: SeriesReads,
) -> None:
    """Findings 5 & 6: manual readings stay provisional; diff rounds once from full precision."""
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-45)
    oct_days = [date(2026, 10, d) for d in range(1, 32)]
    for day in oct_days:
        offset = (day - local_day(0)).days
        _seed_day_data(read, mapping, offset, actual_mwh=9, plan_mwh=10, forecast_mwh=9.5)

    body = read.read("error-cost", month="2026-10")
    assert body["compared_basis"] == "provisional"
    assert body["is_partial_month"] is False
    assert body["production_basis"] == "provisional"
    wb = load_workbook(
        BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2026-10"}).content),
        data_only=True,
    )
    about = {str(r[0]): r[1] for r in wb["About"].iter_rows(min_row=2, values_only=True)}
    assert "settlement output" not in str(about["Basis"]).lower()

    # Exact difference rounding (80.504 vs 80.496 -> diff -0.008 -> -0.01, not -0.00 or +0.01)
    from pyracast.plants.error_cost_month import _diff_payload

    diff = _diff_payload(
        CostPair(Decimal("80.504"), Decimal("10.00")),
        CostPair(Decimal("80.496"), Decimal("10.00")),
    )
    assert diff == {"imbalance_tl": "-0.01", "kupst_tl": "0.00"}
    assert _diff_payload(
        CostPair(Decimal("1.00"), Decimal("2.495")),
        CostPair(Decimal("2.495"), Decimal("1.00")),
        whole_tl=True,
    ) == {"imbalance_tl": "1", "kupst_tl": "-1"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", [IncidentKind.GRID, IncidentKind.MAINTENANCE, IncidentKind.FAULT])
@pytest.mark.parametrize(
    ("limit", "duration", "expected"), [(25, timedelta(minutes=1), 9.5), (0, HOUR, 0)]
)
def test_dispatch_blocks_both_costs_but_a_technical_limit_does_not(
    series_reads: SeriesReads, kind: IncidentKind, limit: int, duration: timedelta, expected: float
) -> None:
    from pyracast.incidents.models import IncidentRevision
    from pyracast.plants.models import MethodIssue
    from tests.support.invariants import stored_again

    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-40)
    day = _seed_day_data(read, mapping, -1, forecast_mwh=9.5)
    noon = plan_day_start(read, -1) + 12 * HOUR
    record = create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=kind,
        title="",
        notes="",
        starts_at=noon - duration,
        ends_at=noon,
        effect=OutageEffect.GRID_LIMIT,
        grid_limit_mw=limit,
        stations_out=[],
        available_dc_mw=None,
    )
    if limit:
        issue = MethodIssue.objects.get(plant=read.plant, target_date=day)
        revision = IncidentRevision.objects.get(incident=record).pk
        stored_again(issue, inputs={**issue.inputs, "incident_revision_ids": [revision]})
    [compared] = read.compare(-1, -1)
    [marked] = [hour for hour in compared["hours"] if hour["outage"]]
    assert marked["forecast_energy_mwh"] == expected
    assert marked["scored"]
    assert not marked["curtailed"]
    body = read.read("error-cost", month="2026-11")
    [target] = [row for row in body["days"] if row["date"] == day.isoformat()]
    [hour] = [row for row in target["hours"] if row["outage"]]
    assert datetime.fromisoformat(hour["end"]) == noon
    assert hour["forecast_energy_mwh"] == expected
    blocked = kind == IncidentKind.GRID
    assert hour["reason"] == ("grid_outage" if blocked else None)
    assert target["compared_hours"] == len(target["hours"]) - int(blocked)
    for key in ("plan_imbalance_tl", "plan_kupst_tl", "forecast_imbalance_tl", "forecast_kupst_tl"):
        assert (hour[key] is None) is blocked


@pytest.mark.django_db(transaction=True)
def test_settled_costs_keep_their_basis_across_a_meter_gap(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    config = read.plant.current_configuration
    assert config is not None
    conn = provider(read.system, read.plant)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-45)
    day = local_day(-10)
    _seed_market_day(
        day, ptf=Decimal("2000"), smf=Decimal("2500"), direction=BalanceDirection.SHORT
    )
    official_day(read, mapping, -10, energy=dict.fromkeys(range(24), 10))
    read.issue(-10, issued_at=plan_day_start(read, -10) - 16 * HOUR, power_mw=10)
    acquisition(
        (config, conn),
        EpiasSourceKind.SETTLEMENT_INJECTION,
        day=day,
        values=["8"] * 11 + [None] + ["8"] * 12,
    )
    body = read.read("error-cost", month="2026-10")
    assert body["compared_hours"] > 0
    assert body["not_calculated_by_reason"]["missing_output"] >= 1
    assert body["production_basis"] == "settled"


@pytest.mark.django_db(transaction=True)
def test_only_priced_hours_in_each_group_supply_its_seller_and_output(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _seed_licensed_regime(
        read,
        seller=SellerKind.SELF,
        second_row=RegimeRow(
            entry=2,
            first_day=local_day(-10),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.AGGREGATOR,
            scheme=SchemeKind.MARKET,
        ),
    )
    config = read.plant.current_configuration
    assert config is not None
    conn = provider(read.system, read.plant)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-45)
    excluded = _seed_day_data(read, mapping, -11, forecast_mwh=None)
    only = read.read("error-cost", month="2026-10")
    assert only["no_forecast_plan"]
    assert only["compared_basis"] == "none"
    assert only["compared_billing"] == []
    assert only["excluded_basis"] == "provisional"
    assert [segment["seller"] for segment in only["excluded_billing"]] == ["self"]
    day = local_day(-10)
    _seed_market_day(
        day, ptf=Decimal("2000"), smf=Decimal("2500"), direction=BalanceDirection.SHORT
    )
    official_day(read, mapping, -10, energy=dict.fromkeys(range(24), 10))
    read.issue(-10, issued_at=plan_day_start(read, -10) - 16 * HOUR, power_mw=10)
    acquisition((config, conn), EpiasSourceKind.SETTLEMENT_INJECTION, day=day, values=["8"] * 24)
    answer = read.read("error-cost", month="2026-10")
    assert answer["compared_basis"] == "settled"
    assert answer["production_basis"] == answer["excluded_basis"] == "provisional"
    assert answer["excluded_billing"] == only["excluded_billing"]
    assert answer["compared_billing"] == [
        {
            "seller": "aggregator",
            "seller_other": None,
            "from_day": day.isoformat(),
            "to_day": day.isoformat(),
        }
    ]
    days = {row["date"]: row for row in answer["days"]}
    assert days[day.isoformat()]["compared_basis"] == "settled"
    assert days[excluded.isoformat()]["excluded_basis"] == "provisional"
    book = load_workbook(
        BytesIO(
            read.client.get(
                read.path("error-cost/export"),
                {"month": "2026-10"},
                headers={"Accept-Language": "en"},
            ).content
        )
    )
    try:
        facts = {str(row[0]): row[1] for row in book["About"].values}
        assert "settlement output" in str(facts["Basis"])
        assert "aggregator" in str(facts["Who is billed"])
        assert "your company" in str(facts["Billed for plan-only hours"])
        assert "provisional" in str(facts["Plan-only basis"])
        assert list(facts).index("Who is billed") < list(facts).index("Forecast imbalance (TL)")
    finally:
        book.close()


@pytest.mark.django_db(transaction=True)
def test_billing_spans_follow_seller_changes_across_unpriced_dates(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _seed_licensed_regime(
        read,
        seller=SellerKind.AGGREGATOR,
        second_row=RegimeRow(
            entry=2,
            first_day=local_day(-14),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.SELF,
            scheme=SchemeKind.MARKET,
        ),
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-45)
    left, right, last = [_seed_day_data(read, mapping, i).isoformat() for i in (-24, -20, -10)]
    query = {"month": "2026-10"}
    body = read.read("error-cost", **query)
    assert [(s["seller"], s["from_day"], s["to_day"]) for s in body["compared_billing"]] == [
        ("aggregator", left, right),
        ("self", last, last),
    ]
    for lang, company in (("en", "your company"), ("tr", "firmanız")):  # noqa: RUF001
        response = read.client.get(
            read.path("error-cost/export"), query, headers={"Accept-Language": lang}
        )
        book = load_workbook(BytesIO(response.content))
        try:
            label = "Who is billed" if lang == "en" else "Tutar kime yaz\u0131l\u0131r"
            facts = {str(row[0]): row[1] for row in book.worksheets[-1].values}
            billing = str(facts[label])
            assert f"{left}\u2013{right}" in billing
            assert f"{last}: {company}" in billing
            assert f"{last}\u2013{last}" not in billing
        finally:
            book.close()


def _publish_final(day: date, value: int, now: datetime = NOW) -> None:
    seed_final_plans(now)
    request = OfficialRequest.objects.filter(
        contract_version="dpp_final_v1", target_date=day, status="pending"
    ).earliest("pk")
    client = Bulk()
    client.org = 17
    client.value = value
    assert run_official_publication(request.pk, now=now, client=client)


def test_last_plan_reprices_only_deviation_and_never_fills_gaps(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read, seller=SellerKind.AGGREGATOR)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-4)
    for offset in range(-4, 0):
        _seed_day_data(
            read,
            mapping,
            offset,
            skip_plan=offset in (-3, -2),
            forecast_mwh=None if offset == -3 else 10,
        )
    old = read.read("error-cost", month="2026-11")
    _publish_final(local_day(-4), 0)
    waiting = read.read("error-cost", month="2026-11")
    assert waiting["kupst_plan"] == "first"
    assert waiting["compared_plan"] == old["compared_plan"]
    _publish_final(local_day(-2), 9)
    partial = read.read("error-cost", month="2026-11")
    first, _, _, latest = partial["days"][-4:]
    count = len(first["hours"])
    assert first["hours"][0]["plan_kupst_tl"] == "1125.00"
    assert old["kupst_plan"] == "first"
    assert partial["kupst_plan"] == "last"
    assert first["hours"][0]["final_plan_mwh"] == 0
    assert latest["hours"][0]["final_plan_mwh"] is None
    assert latest["compared_plan"]["kupst_tl"] is None
    assert latest["compared_forecast"]["kupst_tl"] is None
    assert latest["compared_difference"]["kupst_tl"] is None
    assert partial["compared_plan"]["imbalance_tl"] == old["compared_plan"]["imbalance_tl"]
    extra = len(partial["days"][-2]["hours"])
    assert partial["compared_plan"]["kupst_hours"] == count + extra
    assert partial["compared_plan"]["imbalance_hours"] == count + len(latest["hours"])
    assert Decimal(partial["compared_difference"]["kupst_tl"]) == -1100 * count + 25 * extra
    _publish_final(local_day(-3), 8)
    updated = read.read("error-cost", month="2026-11")
    only, last = updated["days"][-3:-1]
    assert last["compared_plan"]["imbalance_tl"] is None
    assert last["compared_forecast"]["imbalance_tl"] is None
    assert last["compared_plan"]["kupst_tl"] == "0.00"
    assert updated["compared_plan"]["kupst_hours"] == count + len(last["hours"])
    assert only["no_forecast_plan"]["imbalance_tl"] is None
    assert updated["no_forecast_plan"]["kupst_hours"] == len(only["hours"])
    assert Decimal(updated["no_forecast_plan"]["kupst_tl"]) == 45 * len(only["hours"])
    assert updated["excluded_basis"] == "provisional"
    assert updated["excluded_billing"][0]["seller"] == "aggregator"
    response = read.client.get(read.path("error-cost/export"), {"month": "2026-11"})
    book = load_workbook(BytesIO(response.content))
    facts = {row[0]: row[1] for row in book.worksheets[-1].values}
    assert facts["KÜPST plan"] == "Last KGÜP"
    assert facts["KÜPST hours"] == count + len(last["hours"])
    assert facts["KGÜP KÜPST (TL)"] == 1125 * count
    assert facts["No-forecast KÜPST hours"] == len(only["hours"])
    assert "Last KGÜP (MWh)" in next(book.worksheets[1].values)


def test_pooled_last_plan_without_first_is_a_lower_bound(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-1)
    OfficialScheduleUnit.objects.create(
        mapping=mapping, organization_id=17, uevcb_id=30, uevcb_eic="40W0123456789ABD"
    )
    day = _seed_day_data(read, mapping, -1, skip_plan=True)
    _publish_final(day, 4)
    result = read.read("error-cost", month="2026-11")
    assert result["plan_mode"] == "paired"
    row = result["days"][-1]
    assert row["hours"][0]["final_plan_mwh"] == 8
    assert row["hours"][0]["plan_kupst_tl"] == "45.00"
    for group in (row, result):
        assert group["compared_plan"]["kupst_lower_bound"]
        assert group["compared_plan"]["imbalance_hours"] == 0
        assert group["compared_difference"]["kupst_tl"] is None
    book = load_workbook(
        BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).content)
    )
    facts = {row[0]: row[1] for row in book.worksheets[-1].values}
    assert "at least" in str(facts["KÜPST plan"])
    assert "KÜPST difference (TL)" not in facts


def test_incompatible_final_does_not_substitute_the_first_plan(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.AC_GENERATION, first_offset=-1)
    day = _seed_day_data(read, mapping, -1)
    _publish_final(day, 9)
    assert deviation_plans(read.plant, day, day).final_mwh is None
    result = read.read("error-cost", month="2026-11")
    assert result["plan_mode"] == "no_plan"
    assert result["compared_plan"] is None
    assert result["days"][-1]["not_calculated_by_reason"]["missing_plan"] > 0


def test_earlier_month_and_late_zero_correction_use_separate_references(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    offset = (date(2025, 12, 31) - local_day(0)).days
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=offset)
    _seed_day_data(read, mapping, offset, forecast_mwh=None)
    yesterday = _seed_day_data(read, mapping, -1)
    _publish_final(yesterday, 9)
    before = read.read("error-cost", month="2026-11")
    assert before["compared_plan"]["kupst_tl"] == "0.00"
    _publish_final(yesterday, 0, NOW + timedelta(days=1))
    after = read.read("error-cost", month="2026-11")
    assert after["days"][-1]["hours"][0]["plan_kupst_tl"] == "1125.00"
    assert after["compared_plan"]["imbalance_tl"] == before["compared_plan"]["imbalance_tl"]
    older = read.read("error-cost", month="2025-12")
    assert older["kupst_plan"] == "first"
    assert older["days"][-1]["hours"][0]["final_plan_mwh"] is None
    assert older["no_forecast_plan"]["kupst_hours"] == older["no_forecast_hours"] > 0


def test_only_the_two_newest_compared_days_can_lack_last_plans(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-6)
    for offset in range(-6, 0):
        _seed_day_data(
            read,
            mapping,
            offset,
            plan_mwh=14,
            forecast_mwh=None if offset == -2 else 12,
            skip_smf=offset == -1,
        )
    old = read.read("error-cost", month="2026-11")
    assert old["compared_days"] == 4
    assert old["compared_plan"]["kupst_tl"] == "21340.00"
    for offset in (-1, -2, -6):
        _publish_final(local_day(offset), 11)
        waiting = read.read("error-cost", month="2026-11")
        assert waiting["kupst_plan"] == "first"
        assert waiting["compared_plan"] == old["compared_plan"]
        assert waiting["compared_difference"] == old["compared_difference"]
        assert waiting["no_forecast_plan"] == old["no_forecast_plan"]
    response = read.client.get(read.path("error-cost/export"), {"month": "2026-11"})
    book = load_workbook(BytesIO(response.content))
    facts = {row[0]: row[1] for row in book.worksheets[-1].values}
    assert facts["KÜPST plan"] == "First KGÜP"
    assert facts["KÜPST hours"] == 44
    assert facts["KGÜP KÜPST (TL)"] == 21340
    _publish_final(local_day(-5), 9)
    switched = read.read("error-cost", month="2026-11")
    assert switched["kupst_plan"] == "last"
    assert switched["compared_plan"]["kupst_hours"] == 22
    assert switched["compared_plan"]["kupst_tl"] == "1540.00"
    assert switched["compared_difference"]["kupst_tl"] == "4070.00"
    assert switched["no_forecast_plan"]["kupst_tl"] == "1540.00"
    assert switched["compared_plan"]["imbalance_tl"] == old["compared_plan"]["imbalance_tl"]


def test_oversized_pooled_last_plan_leaves_the_day_unpriced(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-1)
    OfficialScheduleUnit.objects.create(
        mapping=mapping, organization_id=17, uevcb_id=30, uevcb_eic="40W0123456789ABD"
    )
    day = _seed_day_data(read, mapping, -1, skip_plan=True)
    _publish_final(day, 500)
    result = read.read("error-cost", month="2026-11")
    assert result["plan_mode"] == "no_plan"
    assert result["compared_plan"] is None


def test_plan_only_month_requires_a_priced_last_plan(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_licensed_regime(read)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=-2)
    _seed_day_data(read, mapping, -2, forecast_mwh=None)
    _seed_day_data(read, mapping, -1, forecast_mwh=None, skip_smf=True)
    _publish_final(local_day(-1), 11)
    waiting = read.read("error-cost", month="2026-11")
    assert waiting["kupst_plan"] == "first"
    assert waiting["no_forecast_plan"]["kupst_tl"] == "275.00"
    _publish_final(local_day(-2), 9)
    switched = read.read("error-cost", month="2026-11")
    assert switched["kupst_plan"] == "last"
    assert switched["no_forecast_plan"]["kupst_tl"] == "0.00"


@pytest.fixture
def november(monkeypatch: pytest.MonkeyPatch) -> datetime:
    now = datetime(2026, 11, 17, 13, tzinfo=UTC)
    monkeypatch.setattr("pyracast.plants.error_cost_month.timezone.now", lambda: now)
    monkeypatch.setattr("tests.support.series_reads.TODAY", now.date())
    monkeypatch.setattr("tests.support.series_reads.NOW", now)
    return now


def test_support_uses_only_last_plan_even_during_backfill(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    _seed_licensed_regime(
        read, seller=SellerKind.AGGREGATOR, scheme=SchemeKind.YEKDEM, price=Decimal(6000)
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in range(-5, 0):
        day = _seed_day_data(
            read,
            mapping,
            offset,
            plan_mwh=7 if offset == -4 else 11,
            forecast_mwh=6,
            ptf=Decimal(500),
            smf=Decimal(0),
            direction=BalanceDirection.SURPLUS,
        )
        if offset in (-4, -3):
            _publish_final(day, 8 if offset == -4 else 0, november)
    body = read.read("error-cost", month="2026-11")
    assert body["kupst_plan"] == "first"
    earlier, raised, lowered, missing, _ = body["days"][-5:]
    assert earlier["support_pending"]
    assert "support_loss" not in earlier
    assert "support_loss" not in read.read("error-cost", month="2026-10")
    count = len(raised["hours"])
    hour = raised["hours"][0]
    assert hour["final_plan_mwh"] == 8
    assert hour["support_loss"]["plan_tl"] == "5510.00"
    assert hour["support_loss"]["forecast_tl"] == "16530.00"
    assert hour["support_loss"]["difference_tl"] == "11020.00"
    assert raised["support_loss"]["plan_tl"] == f"{5510 * count}.00"
    assert lowered["hours"][0]["support_loss"]["plan_tl"] == "49590.00"
    assert missing["support_loss"]["plan_tl"] is None
    assert missing["support_loss"]["not_calculated_by_reason"] == {
        "missing_final": len(missing["hours"])
    }
    assert missing["compared_plan"]["kupst_tl"] is not None
    assert body["support_loss"]["plan_tl"] == f"{5510 * count + 49590 * len(lowered['hours'])}.00"
    assert body["support_billing"][0]["seller"] == "aggregator"
    assert body["support_billing"][0]["to_day"] == lowered["date"]
    assert body["support_loss"]["provisional"]
    assert body["is_partial_month"]
    screen = read.read("error-cost", month="2026-11", whole_tl="true")
    assert screen["days"][-4]["hours"][0]["support_loss"]["difference_tl"] == "11020"
    book = load_workbook(
        BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).content)
    )
    facts = {row[0]: row[1] for row in book.worksheets[-1].values}
    assert facts["Lost support · last KGÜP (TL)"] == Decimal(body["support_loss"]["plan_tl"])
    for sheet, value in zip(book.worksheets[:2], (5510 * count, 5510), strict=True):
        rows = iter(sheet.values)
        col = next(rows).index("Lost support · last KGÜP (TL)")
        assert any(row[col] == value for row in rows)


def test_end_of_support_unknown_price_and_pending_exchange_rate(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    day = _seed_day_data(
        read,
        mapping,
        -2,
        skip_plan=True,
        ptf=Decimal(100),
        smf=Decimal(99),
        direction=BalanceDirection.SURPLUS,
    )
    _publish_final(day, 8, november)
    _seed_licensed_regime(read, scheme=SchemeKind.YEKA, scheme_ends_on=day)
    result = read.read("error-cost", month="2026-11")
    assert "support_loss" not in result["days"][-1]
    row = result["days"][-2]
    loss = row["support_loss"]
    assert loss["candidate_mwh"] == len(row["hours"])
    assert loss["plan_tl"] is None
    assert loss["not_calculated_by_reason"] == {"missing_support_price": len(row["hours"])}
    assert row["compared_plan"]["imbalance_tl"] is None
    assert row["compared_plan"]["kupst_tl"] is not None
    _seed_licensed_regime(
        read, scheme=SchemeKind.YEKDEM, price=Decimal("13.3"), unit=SupportPriceUnit.US_CENT_KWH
    )
    rate = read.read("error-cost", month="2026-11")["days"][-2]["support_loss"]
    assert rate["candidate_mwh"] is None
    assert rate["not_calculated_by_reason"] == {"missing_exchange_rate": len(row["hours"])}
    _seed_licensed_regime(read)
    assert "support_loss" not in read.read("error-cost", month="2026-11")


def test_support_with_two_units_needs_both_and_never_compares_pooled_excess(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    _seed_licensed_regime(read, scheme=SchemeKind.YEKA, price=Decimal(500))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    day = _seed_day_data(
        read, mapping, -1, ptf=Decimal("499.99"), smf=Decimal(0), direction=BalanceDirection.SURPLUS
    )
    _publish_final(day, 4, november)
    OfficialScheduleUnit.objects.create(
        mapping=mapping, organization_id=17, uevcb_id=30, uevcb_eic="40W0123456789ABD"
    )
    missing = read.read("error-cost", month="2026-11")["days"][-1]
    assert missing["support_loss"]["not_calculated_by_reason"] == {
        "missing_final": len(missing["hours"])
    }
    earlier = _seed_day_data(
        read,
        mapping,
        -2,
        skip_plan=True,
        ptf=Decimal("499.99"),
        smf=Decimal(0),
        direction=BalanceDirection.SURPLUS,
    )
    _publish_final(earlier, 4, november)
    data = read.read("error-cost", month="2026-11")
    row = data["days"][-2]
    for level in (row["hours"][0], row, data):
        loss = level["support_loss"]
        assert loss["lower_bound"]
        assert loss["forecast_tl"] is None
        assert loss["difference_tl"] is None
    assert row["hours"][0]["support_loss"]["plan_tl"] == "10.01"
    assert row["support_loss"]["plan_tl"] == f"{Decimal('10.0098') * len(row['hours']):.2f}"
    book = load_workbook(
        BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).content)
    )
    facts = {row[0]: row[1] for row in book.worksheets[-1].values}
    assert "at least" in str(facts["Lost support · basis"])


def test_lost_support_reprices_plan_only_after_settlement(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    _seed_licensed_regime(read, scheme=SchemeKind.YEKDEM, price=Decimal(6000))
    config = read.plant.current_configuration
    assert config
    source = (config, provider(read.system, read.plant))
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    day = local_day(-2)
    _seed_market_day(day, ptf=Decimal(500), smf=Decimal(0), direction=BalanceDirection.SURPLUS)
    acquisition(source, day=day, values=["9"] * 24)
    _publish_final(day, 8, november)
    before = read.read("error-cost", month="2026-11")["days"][-2]
    assert before["support_loss"]["provisional"]
    assert before["support_loss"]["plan_tl"] is None
    assert before["support_loss"]["plan_only_tl"] == f"{5510 * len(before['hours'])}.00"
    acquisition(source, EpiasSourceKind.SETTLEMENT_INJECTION, day=day, values=["10"] * 24)
    after = read.read("error-cost", month="2026-11")["days"][-2]
    assert not after["support_loss"]["provisional"]
    assert after["support_loss"]["plan_only_tl"] == f"{11020 * len(after['hours'])}.00"
    assert after["support_loss"]["plan_only_hours"] == len(after["hours"])


def test_support_excludes_instructions_and_waits_for_each_market_input(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    _seed_licensed_regime(read, scheme=SchemeKind.YEKDEM, price=Decimal(6000))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    day = _seed_day_data(read, mapping, -1, curtailed_hour=10, skip_smf=True)
    _publish_final(day, 8, november)
    noon = plan_day_start(read, -1) + 12 * HOUR
    create_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind=IncidentKind.GRID,
        title="",
        notes="",
        starts_at=noon - HOUR,
        ends_at=noon,
        effect=OutageEffect.GRID_LIMIT,
        grid_limit_mw=2,
        stations_out=[],
        available_dc_mw=None,
    )
    for offset in (-2, -3):
        day = local_day(offset)
        read.meter(offset)
        _seed_market_day(
            day, skip_direction=offset == -2, ptf=Decimal(5000 if offset == -3 else 500)
        )
        _publish_final(day, 9, november)
    body = read.read("error-cost", month="2026-11")
    last = body["days"][-1]
    assert last["support_loss"]["not_calculated_by_reason"] == {
        "curtailed": 1,
        "grid_outage": 1,
        "missing_price": len(last["hours"]) - 2,
    }
    reasons = body["support_loss"]["not_calculated_by_reason"]
    assert reasons["missing_direction"] == len(body["days"][-2]["hours"])
    assert reasons["price_out_of_range"] == len(body["days"][-3]["hours"])
    assert reasons["missing_output"] > 0
    assert body["support_billing"] == []
    assert read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).status_code == 200


def test_support_uses_dated_threshold_and_solar_coefficient_without_changing_other_lines(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    _seed_licensed_regime(read, scheme=SchemeKind.YEKA, price=Decimal(6000))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-3, -2, -1):
        day = _seed_day_data(
            read,
            mapping,
            offset,
            ptf=Decimal(500),
            smf=Decimal(110),
            direction=BalanceDirection.SURPLUS,
        )
        _publish_final(day, 8, november)
    for offset, value in ((-2, Decimal("0.90")), (-1, None)):
        assert record(
            Entry(
                MarketDecision(
                    first_day=local_day(offset),
                    title="Revise the threshold and solar coefficient",
                    gazette_url="https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
                    article="Test",
                    is_final=True,
                    read_on=local_day(-3),
                ),
                {"yekdem.solarJ": value, "imbalance.lowPriceThreshold": Decimal(120)},
            ),
            expected=revision(),
        )
    data = read.read("error-cost", month="2026-11")
    before, revised, missing = data["days"][-3:]
    assert before["hours"][0]["support_loss"]["plan_tl"] == "0.00"
    assert revised["hours"][0]["support_loss"]["plan_tl"] == "5550.00"
    assert missing["support_loss"]["not_calculated_by_reason"] == {
        "rate_missing": len(missing["hours"])
    }
    assert missing["compared_plan"]["imbalance_tl"] is not None
    assert missing["compared_plan"]["kupst_tl"] is not None


def test_support_omits_pre_law_days_and_prices_only_known_output(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    _seed_licensed_regime(read, scheme=SchemeKind.YEKDEM, price=Decimal(6000))
    october = read.read("error-cost", month="2026-10")
    assert "support_pending" not in october["days"][17]
    assert october["days"][18]["support_pending"]
    assert "support_pending" not in read.read("error-cost", month="2026-09")
    config = read.plant.current_configuration
    assert config
    source = (config, provider(read.system, read.plant))
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    day = local_day(-2)
    _seed_market_day(day)
    acquisition(
        source,
        EpiasSourceKind.SETTLEMENT_INJECTION,
        day=day,
        values=["9"] * 11 + [None] + ["9"] * 12,
    )
    _publish_final(day, 9, november)
    data = read.read("error-cost", month="2026-11")
    assert data["days"][-2]["support_loss"]["not_calculated_by_reason"] == {"missing_output": 1}
    other = make_system(label="another-workspace")
    client = Client()
    client.force_login(other.member)
    for route in ("error-cost", "error-cost/export"):
        assert client.get(read.path(route), {"month": "2026-11"}).status_code == 403


@pytest.mark.parametrize("scheme", [None, SchemeKind.OTHER])
def test_unknown_pay_does_not_offer_a_support_price(
    series_reads: SeriesReads, november: datetime, scheme: str | None
) -> None:
    read = series_reads
    _seed_licensed_regime(read, scheme=scheme)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    day = _seed_day_data(read, mapping, -2)
    _publish_final(day, 8, november)
    result = read.read("error-cost", month="2026-11")
    assert "support_loss" not in result
    assert "support_loss" not in result["days"][-2]


def test_support_total_includes_hours_without_forecast_before_rounding(
    series_reads: SeriesReads, november: datetime
) -> None:
    read = series_reads
    _seed_licensed_regime(read, scheme=SchemeKind.YEKDEM, price=Decimal("6000.12"))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset, forecast in [(-3, None), (-2, 7.0)]:
        day = _seed_day_data(
            read,
            mapping,
            offset,
            forecast_mwh=forecast,
            ptf=Decimal(500),
            smf=Decimal(0),
            direction=BalanceDirection.SURPLUS,
        )
        _publish_final(day, 8, november)
    result = read.read("error-cost", month="2026-11")
    first, second = result["days"][-3:-1]
    alone, paired = len(first["hours"]), len(second["hours"])
    amount = Decimal("5510.12")
    total = amount * (alone + paired)
    loss = result["support_loss"]
    assert loss["hours"] == paired
    assert loss["plan_tl"] == str(amount * paired)
    assert loss["priced_hours"] == loss["plan_mwh"] == paired + alone
    assert loss["total_tl"] == str(total)
    assert first["support_loss"]["total_tl"] == str(amount * alone)
    assert first["hours"][0]["support_loss"]["total_tl"] == "5510.12"
    screen = read.read("error-cost", month="2026-11", whole_tl="true")
    assert screen["support_loss"]["total_tl"] == str(round(total))
    book = load_workbook(
        BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2026-11"}).content)
    )
    column = "Lost support · total (TL)"
    facts = {row[0]: row[1] for row in book.worksheets[-1].values}
    assert Decimal(str(facts[column])) == total
    assert facts["Lost support · priced hours"] == paired + alone
    for sheet in book.worksheets[:2]:
        rows = iter(sheet.values)
        idx = next(rows).index(column)
        assert sum(Decimal(str(row[idx] or 0)) for row in rows) == total


def test_unpublished_first_plan_keeps_last_plan_for_support(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.metering.models import OfficialScheduleJob
    from tests.support.job_states import await_official_schedule_publication

    read = series_reads
    _seed_licensed_regime(read, scheme=SchemeKind.YEKDEM, price=Decimal(6000))
    now = datetime(2027, 1, 3, 10, tzinfo=UTC)
    monkeypatch.setattr("pyracast.plants.error_cost_month.timezone.now", lambda: now)
    offset = (date(2027, 1, 1) - local_day(0)).days
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=offset - 5)
    day = _seed_day_data(
        read,
        mapping,
        offset,
        skip_plan=True,
        forecast_mwh=7,
        ptf=Decimal(500),
        smf=Decimal(0),
        direction=BalanceDirection.SURPLUS,
    )
    job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=day,
        available_at=datetime.combine(day, time(16), MARKET_ZONE).astimezone(UTC),
    )
    await_official_schedule_publication(job, now=now, partial=False, competing=(), expect_next=None)
    _publish_final(day, 8, now)
    result = read.read("error-cost", month="2027-01")
    assert result["plan_mode"] == "unpublished_2027"
    assert result["compared_plan"] is None
    hour = result["days"][0]["hours"][0]
    assert hour["support_loss"]["plan_tl"] == "5510.00"
    assert hour["final_plan_mwh"] == 8
    book = load_workbook(
        BytesIO(read.client.get(read.path("error-cost/export"), {"month": "2027-01"}).content)
    )
    rows = iter(book.worksheets[1].values)
    header = next(rows)
    assert "First KGÜP (MWh)" not in header
    assert next(rows)[header.index("Last KGÜP (MWh)")] == 8
    facts = {row[0]: row[1] for row in book.worksheets[-1].values}
    assert "First plans are not published" in str(facts["Basis"])
