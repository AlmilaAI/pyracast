import json
from datetime import UTC, date, datetime
from pathlib import Path

from django.utils import translation

from pyracast.notifications.formats import file_name
from pyracast.plants.comparison_workbook import comparison_filename
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.performance import ComparisonResult


def test_report_filenames_distinguish_equal_or_unsafe_names() -> None:
    day = date(2026, 11, 16)
    vectors = Path(__file__).parent / "fixtures" / "report_identity_vectors.json"
    units = DisplayUnits("not_recorded", "MWh", "MW", "MWp", "MW AC", 1, 0.01, 2, 0.001, 3)
    for key, (workspace, plant, ws, site) in enumerate(json.loads(vectors.read_text()), 1):
        stem = f"pyracast-w{key}-{ws}-p{key + 20}-{site}"
        data = ComparisonResult(
            tenant_id=key,
            workspace_name=workspace,
            region_id=key + 20,
            plant_id=key + 20,
            plant_name=plant,
            configuration_id=None,
            timezone="UTC",
            start_date=day,
            end_date=day,
            first_forecast_date=None,
            first_daily_forecast_date=None,
            evaluated_at=datetime(2026, 11, 17, tzinfo=UTC),
            gate=None,
            gates=(),
            beside=None,
            comparison_interval_minutes=60,
            requested_days=0,
            counted_days=(),
            daylight_intervals=0,
            compared_intervals=0,
            forecast_name="forecast",
            plan_state="none",
            all_provisional=False,
            forecast_error_total_mwh=None,
            forecast_error_average_mwh=None,
            forecast_error_share=None,
            plan_error_share=None,
            plan_error_total_mwh=None,
            plan_error_average_mwh=None,
            lower_error=None,
            display_units=units,
            days=(),
        )
        with translation.override("en"):
            assert comparison_filename(data) == f"{stem}-{day}-{day}-comparison.xlsx"
        from pyracast.plants.report_identity import MailIdentity, ReportIdentity, export_stem

        identity = ReportIdentity(key, workspace, key + 20, plant)
        assert export_stem(identity) == stem
        unique_mail = MailIdentity(key, workspace, key + 20, plant, show_plant_id=False)
        duplicate_mail = MailIdentity(key, workspace, key + 20, plant, show_plant_id=True)
        assert file_name(unique_mail, day, "09:15") == f"{site}-{day}-0915.xlsx"
        assert file_name(duplicate_mail, day, "09:15") == f"{site}-{key + 20}-{day}-0915.xlsx"
        if plant == "Ova🌞GES":
            assert identity.plant_label == "Ova🌞GES"


def test_display_names_keep_word_boundaries_when_flattened() -> None:
    from pyracast.plants.report_identity import (
        ReportIdentity,
        export_stem,
        time_zone_label,
        workbook_heading,
    )

    report = ReportIdentity(1, "West\tPark", 2, "North\nplant")
    assert report.workspace_label == "West Park"
    assert report.plant_label == "North plant"
    assert workbook_heading(report) == "North plant · West Park"
    assert workbook_heading(report, " 2026-09-28") == "North plant · West Park 2026-09-28"
    assert export_stem(report) == "pyracast-w1-west-park-p2-north-plant"
    for space in ("\r\n", "\v", "\f", "\x85", "\u2028", "\u2029"):
        assert ReportIdentity(1, "Site", 2, f"East{space}array").plant_label == "East array"

    with translation.override("tr"):
        assert time_zone_label("Europe/Istanbul") == "Türkiye saati (UTC+3)"
    with translation.override("en"):
        assert time_zone_label("Europe/Istanbul") == "Türkiye time (UTC+3)"
    assert time_zone_label("UTC") == "UTC"
    assert (
        time_zone_label("Europe/Berlin", start_date=date(2026, 10, 25), end_date=date(2026, 10, 25))
        == "UTC+2 / UTC+1"
    )
    assert time_zone_label("Europe/Berlin") == "UTC+1 / UTC+2"
    assert (
        time_zone_label("Asia/Kolkata", start_date=date(2026, 6, 1), end_date=date(2026, 6, 1))
        == "UTC+5:30"
    )
    assert (
        time_zone_label("America/New_York", start_date=date(2026, 6, 1), end_date=date(2026, 6, 1))
        == "UTC-4"
    )
