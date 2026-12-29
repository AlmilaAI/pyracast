from __future__ import annotations

import base64
import csv
import io
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.accounts.feed_tokens import BASIC_USERNAME, mint_feed_token
from pyracast.api.export_lock import HEAVY_EXPORT_LOCK
from pyracast.incidents.models import IncidentKind, OutageEffect
from pyracast.incidents.operations import create_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.orchestration.portfolio import load_portfolio_day
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MeasurementBasis,
    MethodIssue,
    MethodIssueVersion,
    Plant,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.portfolio_csv import CSV_HEADERS, neutralize_csv_text
from pyracast.regions.operations import submit_region
from pyracast.xlsx import XLSX_MIME
from tests.support.approvals import approve_region
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.excel_standard import Profile, evaluate_own_rules
from tests.support.method_email import issue
from tests.support.method_issues import enroll
from tests.support.support_visits import operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def _basic(secret: str) -> dict[str, str]:
    encoded = base64.b64encode(f"{BASIC_USERNAME}:{secret}".encode()).decode("ascii")
    return {"Authorization": f"Basic {encoded}"}


def _add_plant(
    system: System,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str,
    lat: float,
    lon: float,
    basis: MeasurementBasis = MeasurementBasis.NET_EXPORT,
    eic: str = "",
    verified_eic: str | None = None,
    approved: bool = True,
) -> tuple[Plant, Any]:
    region = submit_region(
        Member(system.member),
        system.tenant.pk,
        name=name,
        latitude=lat,
        longitude=lon,
    )
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        region.pk,
        PlantParameters(
            production_start=plant_today(),
            name=name,
            measurement_basis=basis,
        ),
        Values(
            25,
            25,
            inverter_capacity_mw=25 if basis is MeasurementBasis.AC_GENERATION else None,
        ),
    )
    if approved:
        approve_region(
            system.admin,
            region.pk,
            NOW - timedelta(days=2),
            verified_market_code=None,
        )
        plant.refresh_from_db()
    if eic and plant.current_configuration_id is not None:
        from pyracast.plants.models import PlantConfiguration

        PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(eic=eic)
    if verified_eic is not None:
        EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=1000 + plant.pk,
            eic=verified_eic,
            name=name,
            enabled=True,
            connected_by=system.admin,
        )
    facts = enroll(system, plant, monkeypatch, at=NOW) if approved else None
    return plant, facts


def test_consolidated_workbook_and_csv_integrity_outages_and_formula_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    system = make_system(approved=True)
    system.tenant.name = "=CMD|' /C calc'!A0 Güneş"
    system.tenant.save(update_fields=("name",))
    tomorrow = NOW.date() + timedelta(days=1)

    # Plant 1: normal + verified EIC + formula-like name + active full outage on hour 10-11.
    p1 = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="=SUM(A1:A2) Doğu"),
        Values(25, 25),
    )
    EpiasConnection.objects.create(
        plant=p1,
        provider_plant_id=701,
        eic="40W000000000701A",
        name="Doğu",
        enabled=True,
        connected_by=system.admin,
    )
    f1 = enroll(system, p1, monkeypatch, at=NOW)
    issue(f1, tomorrow, NOW - timedelta(hours=1), 10.0, daylight_hours=(9, 12))
    day_start, _day_end = local_day_bounds(tomorrow, "Europe/Istanbul")
    create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        p1.pk,
        title="Inverter fault",
        kind=IncidentKind.MAINTENANCE,
        notes="",
        starts_at=day_start + timedelta(hours=10),
        ends_at=day_start + timedelta(hours=11),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=None,
    )

    # Plant 2: normal + unverified PlantConfiguration EIC (must stay blank in exports!).
    _p2, f2 = _add_plant(
        system,
        monkeypatch,
        name="Bat\u0131",
        lat=38.5,
        lon=30.5,
        eic="40W000000000999Z",
        verified_eic=None,
    )
    issue(f2, tomorrow, NOW - timedelta(hours=2), 6.0, daylight_hours=(9, 12))

    # Plant 3: missing forecast (must remain blank, never 0, and leave full total blank!).
    p3, _f3 = _add_plant(system, monkeypatch, name="Kuzey", lat=39.1, lon=31.1)

    # Plant 4: unapproved plant (must be excluded from portfolio completely!).
    _p4, _ = _add_plant(
        system, monkeypatch, name="Pending Site", lat=39.8, lon=31.8, approved=False
    )

    # Plant 5: delivery ended before tomorrow (must be excluded for tomorrow!).
    p5, f5 = _add_plant(system, monkeypatch, name="Stopped Delivery", lat=37.2, lon=29.2)
    issue(f5, tomorrow, NOW - timedelta(hours=1), 8.0, daylight_hours=(9, 12))
    p5.region.delivery_ends_at = day_start
    p5.region.save(update_fields=("delivery_ends_at",))

    admin_client = Client()
    admin_client.force_login(system.member)

    # Test both Turkish and English XLSX downloads and XLS1 conformance.
    for lang, expected_sheets in (
        ("tr", ["Portföy özeti", "Santral baz\u0131nda tahmin", "İçe aktarma tablosu"]),
        ("en", ["Portfolio summary", "Plant matrix", "Import table"]),
    ):
        resp = admin_client.get(
            f"/api/tenants/{system.tenant.pk}/portfolio.xlsx",
            headers={"Accept-Language": lang, "Accept": XLSX_MIME},
        )
        assert resp.status_code == 200
        assert resp["Content-Type"] == XLSX_MIME
        assert resp["Cache-Control"] == "private, no-store"
        assert resp["ETag"].startswith('W/"')
        assert "Accept-Language" in resp["Vary"]

        # Passes strict XLS1 XML conformance rules (no formulas, @ on text, widths 8..40, etc.).
        assert evaluate_own_rules(resp.content, Profile()) == {}

        wb = load_workbook(io.BytesIO(resp.content))
        assert wb.sheetnames == expected_sheets

        # Matrix sheet: only 3 included plants (p1, p2, p3), daylight hours 09:00..11:00 only!
        matrix = list(wb.worksheets[1].iter_rows(values_only=True))
        headers = matrix[0]
        assert "09:00" in headers
        assert "10:00" in headers
        assert "11:00" in headers
        assert "00:00" not in headers
        assert "23:00" not in headers
        plant_rows = matrix[1:]
        assert len(plant_rows) == 3
        names_in_matrix = [row[0] for row in plant_rows]
        assert "=SUM(A1:A2) Doğu" in names_in_matrix
        assert "Bat\u0131" in names_in_matrix
        assert "Kuzey" in names_in_matrix
        assert "Pending Site" not in names_in_matrix
        assert "Stopped Delivery" not in names_in_matrix

        by_name = {row[0]: row for row in plant_rows}
        # Plant 1 has verified EIC, hour 10:00 stopped -> 0.0, total = 20.0 (10 + 0 + 10).
        p1_row = by_name["=SUM(A1:A2) Doğu"]
        assert p1_row[1] == "40W000000000701A"
        assert p1_row[-1] == pytest.approx(20.0)
        # Plant 2 has unverified EIC -> blank, total = 18.0 (6 + 6 + 6).
        p2_row = by_name["Bat\u0131"]
        assert p2_row[1] is None
        assert p2_row[-1] == pytest.approx(18.0)
        # Plant 3 missing forecast -> daily total is None (never 0!).
        p3_row = by_name["Kuzey"]
        assert p3_row[-1] is None

        # Summary sheet: full daily total blank (since p3 missing), known subtotal = 38.0,
        # outage impact = 10.0!
        summary_rows = list(wb.worksheets[0].iter_rows(values_only=True))
        summary_map = {row[0]: row[1] for row in summary_rows if len(row) >= 2 and row[0]}
        if lang == "en":
            assert summary_map["Daily forecast (MWh)"] is None
            assert summary_map["Known forecast subtotal (MWh)"] == pytest.approx(38.0)
            assert summary_map["Outage loss (MWh)"] == pytest.approx(10.0)
        else:
            assert summary_map["Günlük tahmin (MWh)"] is None
            assert summary_map["Bilinen tahmin ara toplam\u0131 (MWh)"] == pytest.approx(38.0)
            assert summary_map["Kesinti kayb\u0131 (MWh)"] == pytest.approx(10.0)

    # Test CSV via Basic feed token: BOM, RFC 4180 CRLF, formula neutralization, exact values.
    _tok, secret = mint_feed_token(Member(system.member), system.tenant.pk, label="Power Query")
    csv_resp = Client().get(
        f"/api/feeds/{system.tenant.pk}/portfolio.csv",
        headers={**_basic(secret), "Accept": "text/csv"},
    )
    assert csv_resp.status_code == 200
    assert csv_resp.content.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in csv_resp.content
    decoded = csv_resp.content.decode("utf-8-sig")
    parsed = list(csv.DictReader(io.StringIO(decoded)))
    assert tuple(parsed[0].keys()) == CSV_HEADERS
    p1_csv_rows = [r for r in parsed if r["plant_id"] == str(p1.pk)]
    assert len(p1_csv_rows) >= 3
    assert all("06:00" < r["start_time"] < "19:00" for r in p1_csv_rows)
    assert p1_csv_rows[0]["plant_name"] == "\t=SUM(A1:A2) Doğu"
    by_time_p1 = {r["start_time"]: r for r in p1_csv_rows}
    assert by_time_p1["09:00"]["forecast_mwh"] == "10.000"
    assert by_time_p1["10:00"]["forecast_mwh"] == "0.000"
    assert by_time_p1["10:00"]["outage_impact_mwh"] == "10.000"
    assert by_time_p1["10:00"]["outage_status"] == "stopped"
    p3_csv_rows = [r for r in parsed if r["plant_id"] == str(p3.pk)]
    assert all(r["forecast_mwh"] == "" and r["status"] == "missing" for r in p3_csv_rows)

    # Verify neutralize_csv_text edge cases (whitespace + fullwidth equals + empty).
    assert neutralize_csv_text("   ") == ""
    assert neutralize_csv_text("Safe Name") == "Safe Name"
    assert neutralize_csv_text(" =1+1") == "\t=1+1"
    assert neutralize_csv_text("\uff1d1+1") == "\t\uff1d1+1"
    assert neutralize_csv_text("@SUM(A1)") == "\t@SUM(A1)"

    # Conditional GET (ETag / If-None-Match -> 304), wildcard *, and support visit always 200.
    etag = csv_resp["ETag"]
    not_mod = Client().get(
        f"/api/feeds/{system.tenant.pk}/portfolio.csv",
        headers={**_basic(secret), "If-None-Match": etag},
    )
    assert not_mod.status_code == 304
    assert not_mod.content == b""

    not_mod_star = Client().get(
        f"/api/feeds/{system.tenant.pk}/portfolio.csv",
        headers={**_basic(secret), "If-None-Match": 'W/"other", *'},
    )
    assert not_mod_star.status_code == 304

    # Non-matching ETag returns full 200; matching ETag on session request returns 304.
    miss_etag = Client().get(
        f"/api/feeds/{system.tenant.pk}/portfolio.csv",
        headers={**_basic(secret), "If-None-Match": 'W/"mismatch"'},
    )
    assert miss_etag.status_code == 200
    session_xlsx = admin_client.get(f"/api/tenants/{system.tenant.pk}/portfolio.xlsx")
    assert session_xlsx.status_code == 200
    session_304 = admin_client.get(
        f"/api/tenants/{system.tenant.pk}/portfolio.xlsx",
        headers={"If-None-Match": session_xlsx["ETag"]},
    )
    assert session_304.status_code == 304

    # Invalid token with matching ETag STILL gets 401 (never 304!).
    bad_etag = Client().get(
        f"/api/feeds/{system.tenant.pk}/portfolio.csv",
        headers={**_basic("pyr_feed_invalid"), "If-None-Match": etag},
    )
    assert bad_etag.status_code == 401

    # Support visit gets full 200 even with matching ETag.
    s_client, visit = operator_in_visit(system.tenant)
    s_headers = support_headers(s_client, visit)
    session_csv = admin_client.get(f"/api/tenants/{system.tenant.pk}/portfolio.csv")
    visit_csv = s_client.get(
        f"/api/tenants/{system.tenant.pk}/portfolio.csv",
        headers={**s_headers, "If-None-Match": session_csv["ETag"]},
    )
    assert visit_csv.status_code == 200

    # Out-of-range delivery date returns 400 date_out_of_range.
    bad_date = admin_client.get(f"/api/tenants/{system.tenant.pk}/portfolio.csv?date=2020-01-01")
    assert bad_date.status_code == 400
    assert bad_date.json()["code"] == "date_out_of_range"

    # Contended HEAVY_EXPORT_LOCK returns 429 throttled with Retry-After.
    assert HEAVY_EXPORT_LOCK.acquire(blocking=False)
    try:
        busy = admin_client.get(f"/api/tenants/{system.tenant.pk}/portfolio.csv")
        assert busy.status_code == 429
        assert int(busy["Retry-After"]) >= 1
    finally:
        HEAVY_EXPORT_LOCK.release()


def test_mixed_basis_duplicate_names_versions_stale_updating_and_failed_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    system = make_system(approved=True)
    system.tenant.name = "Mixed Group"
    system.tenant.save(update_fields=("name",))
    tomorrow = NOW.date() + timedelta(days=1)

    # Plant A: net_export, duplicate name "Güneş", updated via MethodIssueVersion, provisional=True.
    pa, fa = _add_plant(
        system,
        monkeypatch,
        name="Güneş",
        lat=38.1,
        lon=30.1,
        basis=MeasurementBasis.NET_EXPORT,
    )
    iss_a = issue(
        fa,
        tomorrow,
        NOW - timedelta(hours=2),
        10.0,
        daylight_hours=(9, 11),
        diagnostics={"method": {"record_days": 5}},
    )
    MethodIssueVersion.objects.create(
        issue=iss_a,
        plant=pa,
        capacity=iss_a.capacity,
        version_number=1,
        call_fingerprint="b" * 64,
        day_fingerprint="a" * 64,
        reason="outage_record",
        calculated_at=NOW - timedelta(minutes=11),
        committed_at=NOW - timedelta(minutes=10),
        payloads=iss_a.payloads,
        steps=iss_a.steps,
        stages=iss_a.stages,
        inputs=iss_a.inputs,
        diagnostics=iss_a.diagnostics,
    )

    # Plant B: ac_generation, same name "Güneş", failed update.
    pb, fb = _add_plant(
        system,
        monkeypatch,
        name="Güneş",
        lat=38.4,
        lon=30.4,
        basis=MeasurementBasis.AC_GENERATION,
    )
    iss_b = issue(fb, tomorrow, NOW - timedelta(days=2), 5.0, daylight_hours=(9, 11))
    ForecastUpdateState.objects.create(
        plant=pb,
        reference_at=iss_b.reference_at,
        slot_at=iss_b.slot_at,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=1,
        focus_date=tomorrow,
        target_call_fingerprint="c" * 64,
        status=ForecastUpdateStatus.FAILED,
        due_since=NOW - timedelta(minutes=5),
        available_at=NOW,
        settled_at=NOW,
    )

    # Plant C: updating status + damaged stored issue on Plant D.
    pc, fc = _add_plant(system, monkeypatch, name="Updating", lat=38.7, lon=30.7)
    iss_c = issue(fc, tomorrow, NOW - timedelta(hours=1), 7.0, daylight_hours=(9, 11))
    ForecastUpdateState.objects.create(
        plant=pc,
        reference_at=iss_c.reference_at,
        slot_at=iss_c.slot_at,
        call_scope=ForecastUpdateCallScope.AHEAD,
        lane=ForecastUpdateLane.FORWARD,
        priority_band=1,
        focus_date=tomorrow,
        target_call_fingerprint="d" * 64,
        status=ForecastUpdateStatus.PENDING,
        due_since=NOW - timedelta(minutes=1),
        available_at=NOW,
    )

    pd, fd = _add_plant(system, monkeypatch, name="Damaged", lat=38.9, lon=30.9)
    iss_template = issue(fd, tomorrow - timedelta(days=1), NOW - timedelta(hours=1), 4.0)
    MethodIssue.objects.create(
        plant=pd,
        capacity=iss_template.capacity,
        facts=fd,
        configuration_id=pd.current_configuration_id,
        target_date=tomorrow,
        slot_at=NOW - timedelta(hours=1),
        reference_at=NOW - timedelta(hours=1),
        issued_at=NOW - timedelta(hours=1),
        cutoff_at=iss_template.cutoff_at + timedelta(days=1),
        version=iss_template.version,
        mode="paid",
        status="issued",
        origin=iss_template.origin,
        payloads={"60": {"broken": True}},
        outage_scenarios={},
        steps=iss_template.steps,
        inputs=iss_template.inputs,
        diagnostics=iss_template.diagnostics,
    )

    # Plant E: stale (without update failure) and disabled EpiasConnection (EIC must stay blank).
    pe, fe = _add_plant(system, monkeypatch, name="Stale", lat=39.1, lon=31.1)
    EpiasConnection.objects.create(
        plant=pe,
        provider_plant_id=9001,
        eic="40W000000009001A",
        name="Stale",
        enabled=False,
        connected_by=system.admin,
    )
    issue(fe, tomorrow, NOW - timedelta(days=2), 3.0, daylight_hours=(9, 11))
    create_incident(
        Member(system.member),
        system.tenant.pk,
        pe.region_id,
        pe.pk,
        title="Unknown loss",
        kind=IncidentKind.FAULT,
        notes="",
        starts_at=NOW - timedelta(hours=1),
        ends_at=None,
        effect=OutageEffect.UNKNOWN,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=None,
    )

    portfolio = load_portfolio_day(Member(system.member), system.tenant.pk, target_date=tomorrow)
    assert portfolio.has_mixed_measurement_bases()
    by_id = {p.plant_id: p for p in portfolio.plants}
    assert by_id[pa.pk].display_name == f"Güneş (#{pa.region_id})"
    assert by_id[pb.pk].display_name == f"Güneş (#{pb.region_id})"
    assert by_id[pa.pk].provisional is True
    assert by_id[pb.pk].status.value == "update_failed"
    assert by_id[pc.pk].status.value == "updating"
    assert by_id[pd.pk].status.value == "missing"
    assert by_id[pe.pk].status.value == "stale"
    assert by_id[pe.pk].outage_status.value == "unknown_impact"
    assert by_id[pe.pk].eic == ""

    # Workbook with mixed measurement bases passes XLS1 rules cleanly in both EN and TR!
    admin_client = Client()
    admin_client.force_login(system.member)
    for lang in ("en", "tr"):
        resp = admin_client.get(
            f"/api/tenants/{system.tenant.pk}/portfolio.xlsx?date={tomorrow.isoformat()}",
            headers={"Accept-Language": lang},
        )
        assert resp.status_code == 200
        assert evaluate_own_rules(resp.content, Profile()) == {}


def test_fifty_plant_portfolio_runs_in_bounded_constant_sql_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    system = make_system(approved=True)
    system.tenant.name = "Aggregator 50"
    system.tenant.save(update_fields=("name",))
    tomorrow = NOW.date() + timedelta(days=1)

    for idx in range(50):
        lat = 37.5 + (idx // 10) * 0.25
        lon = 30.0 + (idx % 10) * 0.25
        _plant, facts = _add_plant(
            system,
            monkeypatch,
            name=f"GES-{idx:02d}",
            lat=lat,
            lon=lon,
            verified_eic=f"40W00000000{idx:04d}A",
        )
        issue(facts, tomorrow, NOW - timedelta(hours=1), 2.0, daylight_hours=(9, 11))

    with CaptureQueriesContext(connection) as queries:
        portfolio = load_portfolio_day(
            Member(system.member), system.tenant.pk, target_date=tomorrow
        )

    assert len(portfolio.plants) == 50
    # Strict O(1) SQL query bound (must NOT scale linearly with 50 plants!).
    assert len(queries) <= 15, f"Expected <= 15 SQL queries for 50 plants, got {len(queries)}"
    # Exact portfolio total: 50 plants * 2 daylight hours * 2.0 MWh = 200.0 MWh.
    total_mwh = sum(p.daily_forecast_mwh or 0.0 for p in portfolio.plants)
    assert total_mwh == pytest.approx(200.0)


def test_partial_outages_past_days_incomplete_polar_and_empty_portfolios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from pyracast.accounts.feed_tokens import FeedAuthError, FeedGrant
    from pyracast.method_forecasts.part_out import WHOLE_PLANT, DayWithoutLosses
    from pyracast.orchestration.portfolio import _solar_daylight_hours, _without_outage_baseline
    from pyracast.plants.incident_forecasts import KnownOutages
    from pyracast.plants.models import PlantConfiguration
    from pyracast.plants.portfolio_workbook import portfolio_workbook
    from pyracast.shared_correction.part_out import WholeHour, WholePlantDay

    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    # Empty workspace (no plants) builds a valid XLS1 workbook.
    empty_sys = make_system(approved=True, label="empty")
    empty_portfolio = load_portfolio_day(Member(empty_sys.member), empty_sys.tenant.pk)
    assert empty_portfolio.plants == ()
    assert evaluate_own_rules(portfolio_workbook(empty_portfolio), Profile()) == {}

    # Direct load_portfolio_day with wrong-tenant FeedGrant raises FeedAuthError.
    with pytest.raises(FeedAuthError):
        load_portfolio_day(
            FeedGrant(token_id=999, tenant_id=empty_sys.tenant.pk + 1, generation=1),
            empty_sys.tenant.pk,
        )

    # All-missing workspace builds a valid XLS1 workbook.
    missing_sys = make_system(approved=True, label="allmissing")
    _p_miss, _ = _add_plant(missing_sys, monkeypatch, name="NoForecast", lat=38.0, lon=30.0)
    missing_portfolio = load_portfolio_day(Member(missing_sys.member), missing_sys.tenant.pk)
    assert evaluate_own_rules(portfolio_workbook(missing_portfolio), Profile()) == {}

    # Polar-night coordinates return empty daylight hours.
    polar_cfg = PlantConfiguration(latitude=78.2, longitude=15.6, timezone="UTC")
    assert _solar_daylight_hours(date(2026, 12, 21), polar_cfg) == ()

    # Past delivery day + partial outages (with DayWithoutLosses, without, and damaged stages)
    # + incomplete daylight hour + polar_night issue fallback.
    system = make_system(approved=True, label="edgecases")
    tomorrow = NOW.date() + timedelta(days=1)
    past_day = NOW.date() - timedelta(days=2)
    day_start, day_end = local_day_bounds(tomorrow, "Europe/Istanbul")

    # 1. Partial grid_limit outage WITH DayWithoutLosses whole_plant stage.
    p_stage, f_stage = _add_plant(system, monkeypatch, name="StageOutage", lat=38.1, lon=30.1)
    whole_day = DayWithoutLosses(
        WholePlantDay(
            25.0,
            tuple(WholeHour(10.0 if 9 <= h < 11 else 0.0, ()) for h in range(24)),
        ),
        (),
        1000.0,
    )
    issue(
        f_stage,
        tomorrow,
        NOW - timedelta(hours=1),
        10.0,
        daylight_hours=(9, 11),
        stages={WHOLE_PLANT: whole_day.as_dict()},
    )
    create_incident(
        Member(system.member),
        system.tenant.pk,
        p_stage.region_id,
        p_stage.pk,
        title="Grid cap",
        kind=IncidentKind.GRID,
        notes="",
        starts_at=day_start + timedelta(hours=9),
        ends_at=day_start + timedelta(hours=11),
        effect=OutageEffect.GRID_LIMIT,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=4.0,
    )

    # 2. Partial grid_limit outage WITHOUT DayWithoutLosses stages -> impact stays None.
    p_nostage, f_nostage = _add_plant(system, monkeypatch, name="NoStageOutage", lat=38.3, lon=30.3)
    issue(f_nostage, tomorrow, NOW - timedelta(hours=1), 10.0, daylight_hours=(9, 11))
    create_incident(
        Member(system.member),
        system.tenant.pk,
        p_nostage.region_id,
        p_nostage.pk,
        title="Grid cap no stage",
        kind=IncidentKind.GRID,
        notes="",
        starts_at=day_start + timedelta(hours=9),
        ends_at=day_start + timedelta(hours=11),
        effect=OutageEffect.GRID_LIMIT,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=5.0,
    )

    # 3. Partial outage with damaged stages -> caught cleanly.
    p_badstage, f_badstage = _add_plant(
        system, monkeypatch, name="BadStageOutage", lat=38.5, lon=30.5
    )
    bad_iss = issue(
        f_badstage,
        tomorrow,
        NOW - timedelta(hours=1),
        10.0,
        daylight_hours=(9, 11),
        stages={WHOLE_PLANT: "corrupted"},
    )
    bad_inc = create_incident(
        Member(system.member),
        system.tenant.pk,
        p_badstage.region_id,
        p_badstage.pk,
        title="Grid cap bad stage",
        kind=IncidentKind.GRID,
        notes="",
        starts_at=day_start + timedelta(hours=9),
        ends_at=day_start + timedelta(hours=11),
        effect=OutageEffect.GRID_LIMIT,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=5.0,
    )
    from pyracast.incidents.evidence import select_incidents

    bad_losses = select_incidents(p_badstage.pk, day_start, day_end, NOW)
    assert bad_iss.payloads is not None
    assert (
        _without_outage_baseline(
            bad_iss, None, bad_iss.payloads["60"], (), KnownOutages((), bad_losses), NOW
        )
        is None
    )
    assert bad_inc.pk is not None

    # 4. Incomplete forecast (one daylight hour energy_mwh=None) + polar_night empty windows.
    p_inc, f_inc = _add_plant(system, monkeypatch, name="Incomplete", lat=38.7, lon=30.7)
    base_inc = issue(f_inc, past_day, NOW - timedelta(days=3), 8.0, daylight_hours=(9, 11))
    assert base_inc.payloads is not None
    inc_payload = dict(base_inc.payloads["60"])
    inc_rows = [dict(r) for r in inc_payload["intervals"]]
    for row in inc_rows:
        if row["energy_mwh"] and row["energy_mwh"] > 0:
            row["energy_mwh"] = None
            row["complete"] = False
            break
    inc_payload["intervals"] = inc_rows
    inc_payload["complete"] = False
    inc_payload["daylight"] = {**inc_payload["daylight"], "complete": False, "energy_mwh": None}
    MethodIssue.objects.create(
        plant=p_inc,
        capacity=base_inc.capacity,
        facts=f_inc,
        configuration_id=p_inc.current_configuration_id,
        target_date=tomorrow,
        slot_at=NOW - timedelta(hours=1),
        reference_at=NOW - timedelta(hours=1),
        issued_at=NOW - timedelta(hours=1),
        cutoff_at=day_end,
        version=base_inc.version,
        mode="paid",
        status="issued",
        origin=base_inc.origin,
        payloads={"60": inc_payload},
        outage_scenarios={},
        steps=base_inc.steps,
        inputs=base_inc.inputs,
        diagnostics=base_inc.diagnostics,
    )

    p_polar, f_polar = _add_plant(system, monkeypatch, name="EmptyWindows", lat=38.9, lon=30.9)
    issue(f_polar, tomorrow, NOW - timedelta(hours=1), 5.0, polar_night=True)

    portfolio = load_portfolio_day(Member(system.member), system.tenant.pk, target_date=tomorrow)
    by_id = {p.plant_id: p for p in portfolio.plants}
    assert by_id[p_stage.pk].outage_status.value == "limited"
    assert by_id[p_stage.pk].daily_forecast_mwh == pytest.approx(8.0)
    assert by_id[p_stage.pk].daily_outage_impact_mwh == pytest.approx(12.0)
    assert by_id[p_nostage.pk].outage_status.value == "limited"
    assert by_id[p_nostage.pk].daily_outage_impact_mwh is None
    assert by_id[p_badstage.pk].status.value == "missing"
    assert by_id[p_inc.pk].status.value == "incomplete"
    assert by_id[p_inc.pk].daily_forecast_mwh is None
    assert len(by_id[p_polar.pk].daylight_hours) > 0

    # Past day read works cleanly too.
    past_portfolio = load_portfolio_day(
        Member(system.member), system.tenant.pk, target_date=past_day
    )
    past_by_id = {p.plant_id: p for p in past_portfolio.plants}
    assert past_by_id[p_inc.pk].status.value == "ready"
    assert past_by_id[p_inc.pk].daily_forecast_mwh == pytest.approx(16.0)
