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
from tests.support.immutable_rows import replace_rows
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

        replace_rows(PlantConfiguration.objects.filter(pk=plant.current_configuration_id), eic=eic)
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
    # Raw CSV bytes quote neutralized formula text (F15).
    assert '"\t=SUM(A1:A2) Doğu"' in decoded
    by_time_p1 = {r["start_time"]: r for r in p1_csv_rows}
    assert by_time_p1["09:00"]["forecast_mwh"] == "10"
    assert by_time_p1["09:00"]["outage_status"] == "none"
    assert by_time_p1["09:00"]["outage_impact_mwh"] == "0"
    assert by_time_p1["10:00"]["forecast_mwh"] == "0"
    assert by_time_p1["10:00"]["outage_impact_mwh"] == "10"
    assert by_time_p1["10:00"]["outage_status"] == "stopped"
    assert by_time_p1["10:00"]["provisional"] == "false"
    p3_csv_rows = [r for r in parsed if r["plant_id"] == str(p3.pk)]
    assert all(r["forecast_mwh"] == "" and r["status"] == "missing" for r in p3_csv_rows)

    # Verify neutralize_csv_text edge cases (whitespace, control chars, fullwidth, empty).
    from pyracast.plants.portfolio_csv import _format_mwh

    assert neutralize_csv_text("   ") == ""
    assert neutralize_csv_text("\u200b") == "\u200b"
    assert neutralize_csv_text("Safe Name") == "Safe Name"
    assert neutralize_csv_text(" =1+1") == "\t=1+1"
    assert neutralize_csv_text("\u200b=1+1") == "\t\u200b=1+1"
    assert neutralize_csv_text("\uff1d1+1") == "\t\uff1d1+1"
    assert neutralize_csv_text("@SUM(A1)") == "\t@SUM(A1)"
    assert _format_mwh(1e21) == "1000000000000000000000"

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
    assert by_id[pa.pk].provisional_record_days == 5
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
    base_inc = issue(f_inc, past_day, NOW - timedelta(days=3, hours=1), 8.0, daylight_hours=(9, 11))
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


def test_review_fixes_precision_etag_bases_unknown_impact_effects_and_record_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, date, datetime

    from django.utils import translation

    from pyracast.orchestration.portfolio import _data_fingerprint, _display_names
    from pyracast.plants.portfolio_csv import render_portfolio_csv
    from pyracast.plants.portfolio_types import (
        PortfolioDay,
        PortfolioForecastStatus,
        PortfolioHourValue,
        PortfolioOutageDetail,
        PortfolioOutageStatus,
        PortfolioPlantForecast,
    )
    from pyracast.plants.portfolio_workbook import _effect_label, portfolio_workbook

    # F16: Every OutageEffect member has human-readable EN and TR translations.
    for lang in ("en", "tr"):
        with translation.override(lang):
            for effect in OutageEffect:
                label = _effect_label(effect.value)
                assert label != effect.value, (lang, effect)

    # F17: Disambiguated names never collide even when a plant is literally named "A (#region)"
    # or "A (#pk)".
    system = make_system(approved=True, label="names")
    p_a1, _ = _add_plant(system, monkeypatch, name="Plant A", lat=38.0, lon=30.0)
    p_a2, _ = _add_plant(system, monkeypatch, name="Plant A", lat=38.1, lon=30.1)
    p_coll, _ = _add_plant(
        system, monkeypatch, name=f"Plant A (#{p_a1.region_id})", lat=38.2, lon=30.2
    )
    p_pk_coll, _ = _add_plant(system, monkeypatch, name=f"Plant A (#{p_a2.pk})", lat=38.3, lon=30.3)
    resolved = _display_names([p_pk_coll, p_a1, p_a2, p_coll])
    assert len(set(resolved.values())) == 4
    forced = _display_names(
        [
            Plant(id=1, region_id=9, name="X (#2)"),
            Plant(id=2, region_id=99, name="X"),
            Plant(id=3, region_id=99, name="X"),
        ]
    )
    assert len(set(forced.values())) == 3

    # F04, F05, F08, F13, F14: mixed bases outage separation, unknown impact coverage,
    # provisional column, exact CSV precision, and sensitive ETag.
    h09 = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
    h10 = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)

    def _make_day(val: float, *, record_days: int | None = 9, issue_id: int = 10) -> PortfolioDay:
        p_net = PortfolioPlantForecast(
            plant_id=1,
            region_id=1,
            name="Net One",
            display_name="Net One",
            eic="",
            measurement_basis=MeasurementBasis.NET_EXPORT,
            status=PortfolioForecastStatus.READY,
            outage_status=PortfolioOutageStatus.STOPPED,
            provisional_record_days=record_days,
            issued_at=NOW,
            daylight_hours=(h09, h10),
            hours={
                h09: PortfolioHourValue(h09, h10, val, val, 0.0, PortfolioOutageStatus.NONE),
                h10: PortfolioHourValue(
                    h10,
                    h10 + timedelta(hours=1),
                    0.0004,
                    1.0004,
                    1.0,
                    PortfolioOutageStatus.STOPPED,
                ),
            },
            daily_forecast_mwh=val + 0.0004,
            daily_outage_impact_mwh=1.0,
            known_outage_impact_mwh=1.0,
            active_outages=(
                PortfolioOutageDetail(
                    1, "Net One", h10, h10 + timedelta(hours=1), "reduced_capacity", None, 5.0
                ),
            ),
            issue_id=issue_id,
            version_id=None,
        )
        p_net_unk = PortfolioPlantForecast(
            plant_id=2,
            region_id=2,
            name="Net Unknown",
            display_name="Net Unknown",
            eic="",
            measurement_basis=MeasurementBasis.NET_EXPORT,
            status=PortfolioForecastStatus.READY,
            outage_status=PortfolioOutageStatus.UNKNOWN_IMPACT,
            provisional_record_days=None,
            issued_at=NOW,
            daylight_hours=(h09, h10),
            hours={
                h09: PortfolioHourValue(h09, h10, 2.0, 2.0, 0.0, PortfolioOutageStatus.NONE),
                h10: PortfolioHourValue(
                    h10,
                    h10 + timedelta(hours=1),
                    2.0,
                    None,
                    None,
                    PortfolioOutageStatus.UNKNOWN_IMPACT,
                ),
            },
            daily_forecast_mwh=4.0,
            daily_outage_impact_mwh=None,
            known_outage_impact_mwh=None,
            active_outages=(),
            issue_id=20,
            version_id=None,
        )
        p_ac = PortfolioPlantForecast(
            plant_id=3,
            region_id=3,
            name="AC Plant",
            display_name="AC Plant",
            eic="",
            measurement_basis=MeasurementBasis.AC_GENERATION,
            status=PortfolioForecastStatus.READY,
            outage_status=PortfolioOutageStatus.LIMITED,
            provisional_record_days=None,
            issued_at=NOW,
            daylight_hours=(h09, h10),
            hours={
                h09: PortfolioHourValue(h09, h10, 3.0, 3.0, 0.0, PortfolioOutageStatus.NONE),
                h10: PortfolioHourValue(
                    h10,
                    h10 + timedelta(hours=1),
                    1.0,
                    3.0,
                    2.0,
                    PortfolioOutageStatus.LIMITED,
                ),
            },
            daily_forecast_mwh=4.0,
            daily_outage_impact_mwh=2.0,
            known_outage_impact_mwh=2.0,
            active_outages=(),
            issue_id=30,
            version_id=None,
        )
        plants = (p_net, p_net_unk, p_ac)
        etag = _data_fingerprint(1, "Mix", date(2026, 12, 30), plants)
        return PortfolioDay(
            tenant_id=1,
            workspace_name="Mix",
            delivery_date=date(2026, 12, 30),
            timezone="Europe/Istanbul",
            prepared_at=NOW,
            plants=plants,
            daylight_hours=(h09, h10),
            latest_issued_at=NOW,
            etag=etag,
        )

    day_a = _make_day(1.2344999)
    day_b = _make_day(1.2345001)
    day_non_prov = _make_day(1.2344999, record_days=None)
    day_other_issue = _make_day(1.2344999, issue_id=11)

    # F14: Distinct ETags on subtle float precision, provisional flag, and issue_id.
    assert len({day_a.etag, day_b.etag, day_non_prov.etag, day_other_issue.etag}) == 4

    # F13 & F08: CSV preserves exact precision (1.2344999, 0.0004) and emits provisional column.
    csv_rows_a = list(csv.DictReader(io.StringIO(render_portfolio_csv(day_a).decode("utf-8-sig"))))
    p1_rows = {r["start_time"]: r for r in csv_rows_a if r["plant_id"] == "1"}
    assert p1_rows["09:00"]["forecast_mwh"] == "1.2344999"
    assert p1_rows["09:00"]["provisional"] == "true"
    assert p1_rows["09:00"]["outage_status"] == "none"
    assert p1_rows["10:00"]["forecast_mwh"] == "0.0004"
    assert p1_rows["10:00"]["outage_status"] == "stopped"

    # F04 & F05: XLSX separates NET_EXPORT and AC_GENERATION outage losses, leaves incomplete
    # NET_EXPORT outage loss blank with subtotal=1.0 and coverage="1 / 2", while AC loss=2.0.
    wb_bytes = portfolio_workbook(day_a)
    assert evaluate_own_rules(wb_bytes, Profile()) == {}
    wb = load_workbook(io.BytesIO(wb_bytes))
    summary = wb["Portfolio summary"]
    fact_map = {
        summary.cell(row=r, column=1).value: summary.cell(row=r, column=2).value
        for r in range(2, 25)
        if summary.cell(row=r, column=1).value
    }
    assert fact_map["Grid export outage loss (MWh)"] is None
    assert fact_map["Known grid export outage loss (MWh)"] == pytest.approx(1.0)
    assert fact_map["Grid export outage loss coverage"] == "1 / 2"
    assert fact_map["Inverter output outage loss (MWh)"] == pytest.approx(2.0)
    import_ws = wb["Import table"]
    import_headers = [cell.value for cell in import_ws[1]]
    provisional = import_headers.index("Provisional") + 1
    assert {
        (row[2].value, row[provisional - 1].value) for row in import_ws.iter_rows(min_row=2)
    } == {("1", "true"), ("2", "false"), ("3", "false")}
    statuses = [row[3] for row in wb["Plant matrix"].iter_rows(min_row=2, values_only=True)]
    assert statuses == ["Ready · 9 days of production", "Ready", "Ready"]
    assert "Plants without a forecast" not in fact_map
    assert "Plants with previous forecast" not in fact_map
    assert "Plants updating" not in fact_map
    wb.close()

    # Single-basis partial outage impact + missing hour on outage plant -> subtotal & coverage rows.
    p_missing_hour = PortfolioPlantForecast(
        plant_id=9,
        region_id=9,
        name="Missing Outage Hour",
        display_name="Missing Outage Hour",
        eic="",
        measurement_basis=MeasurementBasis.NET_EXPORT,
        status=PortfolioForecastStatus.MISSING,
        outage_status=PortfolioOutageStatus.STOPPED,
        provisional_record_days=None,
        issued_at=None,
        daylight_hours=(h09, h10),
        hours={},
        daily_forecast_mwh=None,
        daily_outage_impact_mwh=None,
        known_outage_impact_mwh=None,
        active_outages=(),
    )
    single_partial = PortfolioDay(
        tenant_id=1,
        workspace_name="Single",
        delivery_date=date(2026, 12, 30),
        timezone="Europe/Istanbul",
        prepared_at=NOW,
        plants=(day_a.plants[0], p_missing_hour),
        daylight_hours=(h09, h10),
        latest_issued_at=NOW,
        etag="single",
    )
    single_wb = load_workbook(io.BytesIO(portfolio_workbook(single_partial)))
    s_ws = single_wb["Portfolio summary"]
    s_facts = {
        s_ws.cell(row=r, column=1).value: s_ws.cell(row=r, column=2).value
        for r in range(2, 25)
        if s_ws.cell(row=r, column=1).value
    }
    assert s_facts["Outage loss (MWh)"] is None
    assert s_facts["Known outage loss subtotal (MWh)"] == pytest.approx(1.0)
    assert s_facts["Outage loss coverage"] == "1 / 2"
    single_wb.close()


def test_review_fixes_past_day_parity_dirty_update_counted_losses_and_damaged_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.incidents.models import IncidentRevision
    from pyracast.method_forecasts.other_figure import current_outage_figure
    from pyracast.plants.history import plant_outlook

    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    system = make_system(approved=True, label="deepfixes")
    tomorrow = NOW.date() + timedelta(days=1)
    past_day = NOW.date() - timedelta(days=2)
    past_start, _past_end = local_day_bounds(past_day, "Europe/Istanbul")
    tom_start, _tom_end = local_day_bounds(tomorrow, "Europe/Istanbul")

    # F01: Past day with morning issue (9.0 MW) vs newer issue (20.0 MW) and metered 9.0 MWh/h:
    # single-plant plant_outlook picks the 9.0 MW issue (the last before 15:30 of the day before),
    # NOT the newer 20.0 MW issue; portfolio must match plant_outlook identically.
    from typing import cast

    from pyracast.plants.models import ProductionObservation
    from pyracast.update_clock import morning_of

    p_past, f_past = _add_plant(system, monkeypatch, name="PastParity", lat=38.0, lon=30.0)
    morning_issued = morning_of(past_start - timedelta(hours=12))
    intraday_issued = past_start - timedelta(hours=2)
    issue(f_past, past_day, morning_issued, 9.0, daylight_hours=(9, 11))
    issue(f_past, past_day, intraday_issued, 20.0, daylight_hours=(9, 11))
    past_cfg = p_past.current_configuration
    assert past_cfg is not None
    for hour_offset in (9, 10):
        ProductionObservation.objects.create(
            plant=p_past,
            configuration=past_cfg,
            measurement_basis=past_cfg.measurement_basis,
            code_run=past_cfg.code_run,
            starts_at=past_start + timedelta(hours=hour_offset),
            ends_at=past_start + timedelta(hours=hour_offset + 1),
            energy_mwh=9.0,
            recorded_by=system.member,
            source="meter",
        )

    outlook = plant_outlook(
        Member(system.member),
        system.tenant.pk,
        p_past.region_id,
        p_past.pk,
        target_date=past_day,
        replay=current_outage_figure,
    )
    past_port = load_portfolio_day(Member(system.member), system.tenant.pk, target_date=past_day)
    past_p = next(p for p in past_port.plants if p.plant_id == p_past.pk)
    outlook_any = cast(dict[str, Any], outlook)
    assert outlook_any["issue"] is not None
    assert outlook_any["selection"] is not None
    assert past_p.issue_id == outlook_any["selection"].forecast_id
    assert past_p.issued_at == outlook_any["issue"].issued_at
    assert past_p.daily_forecast_mwh == pytest.approx(18.0)

    # F03: Dirty plant after a real capacity change, before ForecastUpdateState exists ->
    # portfolio reports UPDATING (not READY).
    from pyracast.method_forecasts.capacity_save import save_capacity
    from pyracast.plants.capacity import Correct, Row
    from tests.support.method_issues import capacity_of

    p_dirty, f_dirty = _add_plant(system, monkeypatch, name="DirtyPlant", lat=38.2, lon=30.2)
    issue(f_dirty, tomorrow, NOW - timedelta(hours=1), 6.0, daylight_hours=(9, 11))
    save_capacity(
        Member(system.member),
        system.tenant.pk,
        p_dirty.region_id,
        p_dirty.pk,
        capacity_of(p_dirty).revision,
        Correct(Row(1, plant_today(), 15, 18)),
    )

    # F09 & F12: Legacy issue without whole_plant stage + pinned incident revision + retired outage.
    p_leg, f_leg = _add_plant(system, monkeypatch, name="LegacyPinned", lat=38.4, lon=30.4)
    today_start, _today_end = local_day_bounds(NOW.date(), "Europe/Istanbul")
    old_inc = create_incident(
        Member(system.member),
        system.tenant.pk,
        p_leg.region_id,
        p_leg.pk,
        title="Retired past stop",
        kind=IncidentKind.INVERTER,
        notes="",
        starts_at=today_start + timedelta(hours=1),
        ends_at=today_start + timedelta(hours=2),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    pinned_rev = IncidentRevision.objects.get(incident=old_inc)
    leg_iss = issue(f_leg, tomorrow, NOW - timedelta(hours=1), 7.0, daylight_hours=(9, 11))
    leg_fields = {
        field.attname: getattr(leg_iss, field.attname)
        for field in MethodIssue._meta.concrete_fields
        if not field.primary_key and not field.generated
    }
    leg_fields["inputs"] = {**(leg_iss.inputs or {}), "incident_revision_ids": [pinned_rev.pk]}
    leg_iss.delete()
    MethodIssue.objects.create(**leg_fields)

    # F21: Plant with a damaged outage revision must not crash the portfolio for healthy plants.
    p_dmg, f_dmg = _add_plant(system, monkeypatch, name="DamagedOutage", lat=38.6, lon=30.6)
    issue(f_dmg, tomorrow, NOW - timedelta(hours=1), 5.0, daylight_hours=(9, 11))
    dmg_inc = create_incident(
        Member(system.member),
        system.tenant.pk,
        p_dmg.region_id,
        p_dmg.pk,
        title="Corrupt outage",
        kind=IncidentKind.INVERTER,
        notes="",
        starts_at=tom_start + timedelta(hours=9),
        ends_at=tom_start + timedelta(hours=10),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    replace_rows(IncidentRevision.objects.filter(incident=dmg_inc), snapshot={"broken": True})

    # Verify load_portfolio_day succeeds, isolates p_dmg, flags p_dirty as UPDATING,
    # and runs zero SQL queries during _build_plant_forecast (F09).
    from pyracast.orchestration import portfolio as portfolio_mod

    orig_build = portfolio_mod._build_plant_forecast
    build_query_counts: list[int] = []

    def _counting_build(*args: Any, **kwargs: Any) -> Any:
        with CaptureQueriesContext(connection) as q:
            res = orig_build(*args, **kwargs)
        build_query_counts.append(len(q))
        return res

    monkeypatch.setattr(portfolio_mod, "_build_plant_forecast", _counting_build)
    tom_port = load_portfolio_day(Member(system.member), system.tenant.pk, target_date=tomorrow)
    by_id = {p.plant_id: p for p in tom_port.plants}
    assert build_query_counts
    assert all(count == 0 for count in build_query_counts)
    # Real capacity change before ForecastUpdateState exists is NEVER reported as READY;
    # because the test fixture has no stored weather snapshot, due_call_keys marks it unassessable
    # (matching single-plant outlook's forecast_update.state == "failed").
    from pyracast.method_forecasts.forecast_update_scope import due_call_keys

    dirty_outlook = cast(
        dict[str, Any],
        plant_outlook(
            Member(system.member),
            system.tenant.pk,
            p_dirty.region_id,
            p_dirty.pk,
            target_date=tomorrow,
            replay=current_outage_figure,
            pending_calls=due_call_keys,
        ),
    )
    assert dirty_outlook["forecast_update"]["state"] == "failed"
    assert by_id[p_dirty.pk].status.value == "update_failed"
    assert by_id[p_leg.pk].status.value == "ready"
    assert by_id[p_leg.pk].daily_forecast_mwh == pytest.approx(14.0)
    assert by_id[p_dmg.pk].status.value == "missing"
    assert by_id[p_dmg.pk].outage_status.value == "unknown_impact"

    # Cover _step_bounds edge cases, past-day version/damage isolation, and due_call_keys damage.
    from pyracast.orchestration.portfolio import _step_bounds
    from pyracast.stored_data import DamagedStoredDataError

    assert _step_bounds([]) is None
    assert _step_bounds([{"bad": 1}]) is None
    assert _step_bounds([{"start": tom_start.isoformat(), "end": tom_start.isoformat()}]) is None

    # Past day with committed version on p_past + damaged outage on p_dmg (with a past issue).
    issue(f_dmg, past_day, morning_issued, 5.0, daylight_hours=(9, 11))
    assert past_p.issue_id is not None
    past_issue = MethodIssue.objects.get(pk=past_p.issue_id)
    assert past_issue.payloads is not None
    MethodIssueVersion.objects.create(
        issue=past_issue,
        plant=p_past,
        capacity=past_issue.capacity,
        version_number=1,
        call_fingerprint="c" * 64,
        day_fingerprint="d" * 64,
        reason="outage_record",
        calculated_at=NOW - timedelta(hours=2),
        committed_at=NOW - timedelta(hours=1),
        payloads=past_issue.payloads,
        steps=past_issue.steps,
        stages=past_issue.stages,
        inputs=past_issue.inputs,
        diagnostics=past_issue.diagnostics,
    )
    # Also verify _batch_counted_losses skips a source that already has counted_losses attached.
    vars(past_issue)["counted_losses"] = ()
    portfolio_mod._batch_counted_losses([(p_past.pk, past_issue)])
    past_port_v2 = load_portfolio_day(Member(system.member), system.tenant.pk, target_date=past_day)
    past_v2_by_id = {p.plant_id: p for p in past_port_v2.plants}
    assert past_v2_by_id[p_past.pk].version_id is not None
    assert past_v2_by_id[p_dmg.pk].status.value == "missing"

    # Damaged data raised during due_call_keys isolates only that plant.
    real_due = due_call_keys

    def _boom_due(plant: Plant, *args: Any, **kwargs: Any) -> Any:
        if plant.pk == p_dirty.pk:
            raise DamagedStoredDataError("incident_revision", 99, "KeyError")
        return real_due(plant, *args, **kwargs)

    monkeypatch.setattr(portfolio_mod, "due_call_keys", _boom_due)
    boom_port = load_portfolio_day(Member(system.member), system.tenant.pk, target_date=tomorrow)
    boom_by_id = {p.plant_id: p for p in boom_port.plants}
    assert boom_by_id[p_dirty.pk].status.value == "missing"
    assert boom_by_id[p_leg.pk].status.value == "ready"


def test_review_fixes_planned_stop_answered_by_production_and_missing_daylight_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from pyracast.plants.models import ProductionObservation

    today = NOW.date()
    today_start, _today_end = local_day_bounds(today, "Europe/Istanbul")
    # Set clock to 10:30 local so 09:00-10:00 has metered production while 10:00-11:00 is ongoing.
    midday = today_start + timedelta(hours=10, minutes=30)
    monkeypatch.setattr("django.utils.timezone.now", lambda: today_start - timedelta(hours=12))
    system = make_system(approved=True, label="planned")
    p_plan, f_plan = _add_plant(system, monkeypatch, name="PlannedProd", lat=38.0, lon=30.0)
    issue(f_plan, today, today_start - timedelta(hours=12), 10.0, daylight_hours=(9, 11))
    # Create a planned stop before the outage starts (starts_at > created_at -> planned=True).
    create_incident(
        Member(system.member),
        system.tenant.pk,
        p_plan.region_id,
        p_plan.pk,
        title="Planned maintenance",
        kind=IncidentKind.INVERTER,
        notes="",
        starts_at=today_start + timedelta(hours=9),
        ends_at=today_start + timedelta(hours=11),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    cfg = p_plan.current_configuration
    assert cfg is not None
    ProductionObservation.objects.create(
        plant=p_plan,
        configuration=cfg,
        measurement_basis=cfg.measurement_basis,
        code_run=cfg.code_run,
        starts_at=today_start + timedelta(hours=9),
        ends_at=today_start + timedelta(hours=10),
        energy_mwh=8.0,
        recorded_by=system.member,
        source="meter",
    )

    # F06: Daylight window is 09:00-12:00, but 10:00 row is dropped and 11:00 has complete=False.
    p_gap, f_gap = _add_plant(system, monkeypatch, name="GapDaylight", lat=38.2, lon=30.2)
    base_gap = issue(f_gap, today, today_start - timedelta(hours=12), 10.0, daylight_hours=(9, 12))
    assert base_gap.payloads is not None
    gap_payload = dict(base_gap.payloads["60"])
    h10_iso = (today_start + timedelta(hours=10)).isoformat()
    h11_iso = (today_start + timedelta(hours=11)).isoformat()
    edited_rows = []
    for row in gap_payload["intervals"]:
        row_start = datetime.fromisoformat(row["start"])
        if row_start == datetime.fromisoformat(h10_iso):
            continue
        if row_start == datetime.fromisoformat(h11_iso):
            edited_rows.append({**row, "complete": False})
        else:
            edited_rows.append(row)
    gap_payload["intervals"] = edited_rows
    gap_fields = {
        field.attname: getattr(base_gap, field.attname)
        for field in MethodIssue._meta.concrete_fields
        if not field.primary_key and not field.generated
    }
    gap_fields["payloads"] = {"60": gap_payload}
    base_gap.delete()
    MethodIssue.objects.create(**gap_fields)

    monkeypatch.setattr("django.utils.timezone.now", lambda: midday)
    portfolio = load_portfolio_day(
        Member(system.member), system.tenant.pk, target_date=today, now=midday
    )
    by_id = {p.plant_id: p for p in portfolio.plants}

    # F02: 09:00 produced 8 MWh so planned stop is cleared for 09:00, still stopped for 10:00.
    h09_key = (today_start + timedelta(hours=9)).astimezone(UTC)
    h10_key = (today_start + timedelta(hours=10)).astimezone(UTC)
    h11_key = (today_start + timedelta(hours=11)).astimezone(UTC)
    plan_res = by_id[p_plan.pk]
    assert plan_res.hours[h09_key].forecast_mwh == pytest.approx(10.0)
    assert plan_res.hours[h09_key].outage_status.value == "none"
    assert plan_res.hours[h10_key].forecast_mwh == pytest.approx(0.0)
    assert plan_res.hours[h10_key].outage_status.value == "stopped"
    assert plan_res.daily_forecast_mwh == pytest.approx(10.0)

    # F06: Missing 10:00 row and complete=False 11:00 row both force INCOMPLETE & None daily total.
    gap_res = by_id[p_gap.pk]
    assert gap_res.daylight_hours == (h09_key, h10_key, h11_key)
    assert gap_res.hours[h09_key].forecast_mwh == pytest.approx(10.0)
    assert gap_res.hours[h10_key].forecast_mwh is None
    assert gap_res.hours[h11_key].forecast_mwh is None
    assert gap_res.status.value == "incomplete"
    assert gap_res.daily_forecast_mwh is None
