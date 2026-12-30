import json
from pathlib import Path

import pytest

from pyracast.openmeteo import access, ensemble_mean, satellite
from pyracast.openmeteo.series import Model
from pyracast.weather_centres.runs import CENTRE_SOURCES, HOSTED_MODELS, ROADS

WEB = Path("web/src")
CATALOGUE = WEB / "features/public-site/data-sources.json"


@pytest.mark.parametrize("language", ["en", "tr"])
def test_production_sources_have_exactly_one_credit(language: str) -> None:
    assert {s.name for s in CENTRE_SOURCES} == {
        "ENSEMBLE",
        "MET_OFFICE",
        "CLOUD_LAYERS",
        "ICON",
        "WEATHERNEXT",
    }
    assert {s.name: m.value for s, m in HOSTED_MODELS.items()} == {
        "IFS": "ecmwf_ifs025",
        "AIFS": "ecmwf_aifs025_single",
        "GFS": "gfs_global",
    }
    assert {s.name: set(roads) for s, roads in ROADS.items()} == {
        "ENSEMBLE": {"azure", "google", "aws"},
        "MET_OFFICE": {"aws", "azure"},
        "CLOUD_LAYERS": {"aws"},
        "ICON": {"dwd"},
        "WEATHERNEXT": {"google", "paid"},
        "IFS": {"aws"},
        "AIFS": {"aws"},
        "GFS": {"aws"},
    }
    assert {m.value for m in Model} == {"icon_global", *(m.value for m in HOSTED_MODELS.values())}
    assert {mode.value: set(roads) for mode, roads in access.ROADS.items()} == {
        "paid": {"paid", "dwd", "store", "free"},
        "free": {"free"},
    }
    assert ensemble_mean.MODEL == "google_weathernext3_ensemble_mean"
    assert set(satellite.LIGHT_MODELS) == {
        "dwd_sis_europe_africa_v4",
        "eumetsat_lsa_saf_msg",
        "eumetsat_lsa_saf_iodc",
    }
    expected = {
        "google": {"weathernext3", ensemble_mean.MODEL},
        "ecmwf": {"ecmwf_ifs025", "ecmwf_aifs025_single", "enfo", "ecmwf_ifs"},
        "dwd": {"icon_global", satellite.SATELLITE_MODEL},
        "met-office": {"global-deterministic-10km"},
        "noaa": {"gfs_global"},
        "open-meteo": {
            "forecast",
            "single-runs",
            "previous-runs",
            "store",
            "satellite",
            "ensemble",
        },
        "copernicus": {"copernicus_dem90"},
        "eumetsat": set(satellite.LIGHT_MODELS) - {satellite.SATELLITE_MODEL},
        "epias": {"transparency"},
    }
    visible = {
        "google": ("WeatherNext 3", "dynamical.org", "Open-Meteo"),
        "ecmwf": ("AIFS Single", "IFS Ensemble", "Open-Meteo", "AWS", "Google Cloud", "Azure"),
        "dwd": ("ICON Global", "Meteosat SIS v4", "Open-Meteo"),
        "met-office": ("Global Deterministic 10 km", "AWS", "Azure", "CC BY-SA 4.0"),
        "noaa": ("GFS", "NCEP", "Open-Meteo"),
        "open-meteo": ("API", "AWS"),
        "copernicus": ("GLO-90", "Open-Meteo"),
        "eumetsat": ("MDSSFTD", "MSG-IODC", "LSA-207", "Open-Meteo"),
        "epias": ("EPİAŞ Şeffafl\u0131k Platformu",),
    }
    rows = json.loads(CATALOGUE.read_text()) if CATALOGUE.exists() else []
    assert [row["id"] for row in rows] == list(expected)
    for row in rows:
        assert set(row["products"]) == expected[row["id"]]
        description = " ".join((row["name"], row[language], row.get("notice", ""), *row["links"]))
        assert all(term in description for term in visible[row["id"]])


def test_reserves_and_terrain_match_the_catalogue() -> None:
    from pyracast.weather_centres.reading import paid_clouds, roads

    assert paid_clouds._MODEL == "ecmwf_ifs"
    assert {(s.name, r.value): url.split("/")[2] for (s, r), url in roads.ADDRESSES.items()} == {
        ("ENSEMBLE", "azure"): "ai4edataeuwest.blob.core.windows.net",
        ("ENSEMBLE", "google"): "storage.googleapis.com",
        ("ENSEMBLE", "aws"): "ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
        ("MET_OFFICE", "aws"): "met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com",
        ("MET_OFFICE", "azure"): "ukmoeuwest.blob.core.windows.net",
        ("CLOUD_LAYERS", "aws"): "openmeteo.s3.amazonaws.com",
        ("ICON", "dwd"): "opendata.dwd.de",
        ("WEATHERNEXT", "google"): "wn.dynamical.org",
    }
    assert Model.ICON_GLOBAL.domains == ("dwd_icon",)
    assert Model.GFS_GLOBAL.domains == ("ncep_gfs013", "ncep_gfs025")
    source = Path("src/pyracast")
    assert "data/copernicus_dem90/" in (source / "openmeteo/public_store/cells.py").read_text()
    assert (
        "read_place(store, Model.ICON_GLOBAL"
        in (source / "weather_centres/reading/icon.py").read_text()
    )
    collection = (source / "weather_centres/collection.py").read_text()
    assert "read_paid_clouds(" in collection
    assert "return read_weathernext(" in collection


@pytest.mark.parametrize(
    ("language", "path"), [("en", "/data-sources/"), ("tr", "/tr/veri-kaynaklari/")]
)
def test_embedded_credits_match_web_text_and_links(language: str, path: str) -> None:
    from django.template.loader import render_to_string

    from pyracast.forecast_credits import forecast_credits

    web = json.loads((WEB / "lib/forecast-credits.json").read_text())
    credits = forecast_credits(language=language)
    assert dict(credits.links) == web["links"]
    assert credits.catalogue[1] == "https://pyracast.app" + path
    assert web["google"].startswith("© 2024-6 Google LLC,")
    assert web["google"].endswith("not intended, validated, or approved for real world use.")
    for ext in ("txt", "html"):
        output = render_to_string(f"notifications/credits.{ext}", {"credits": credits})
        for key in ("google", "ecmwf", "access"):
            assert output.count(web[key]) == 1
        for label, url in [*web["links"].items(), credits.catalogue]:
            assert label in output
            assert (f'href="{url}"' if ext == "html" else url) in output


def test_portfolio_credits_change_only_the_workbook_validator_after_archival() -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from io import BytesIO

    from openpyxl import load_workbook

    from pyracast.orchestration.portfolio import portfolio_http_etag
    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.portfolio_types import (
        PortfolioDay,
        PortfolioForecastStatus,
        PortfolioOutageStatus,
        PortfolioPlantForecast,
    )
    from pyracast.plants.portfolio_workbook import portfolio_workbook

    now = datetime(2026, 12, 30, 9, tzinfo=UTC)
    plant = PortfolioPlantForecast(
        plant_id=1,
        region_id=1,
        name="Example",
        display_name="Example",
        eic="",
        measurement_basis=MeasurementBasis.NET_EXPORT,
        status=PortfolioForecastStatus.READY,
        outage_status=PortfolioOutageStatus.NONE,
        provisional=False,
        issued_at=now,
        daylight_hours=(),
        hours={},
        daily_forecast_mwh=0,
        daily_outage_impact_mwh=None,
        active_outages=(),
    )
    live = PortfolioDay(1, "Example", now.date(), "Europe/Istanbul", now, (plant,), (), now, "same")
    past = replace(live, prepared_at=now + timedelta(days=1))
    for day in (live, past):
        about = load_workbook(BytesIO(portfolio_workbook(day))).worksheets[-1]
        assert about.title in ("About", "Bilgi")
        labels = [label for label, _ in about.values]
        assert "ECMWF" in labels
        assert ("Google §4(b)" in labels) == (day is live)
    for fmt in ("csv", "xlsx"):
        before, after = (portfolio_http_etag(day, fmt=fmt, language="en") for day in (live, past))
        assert (before != after) == (fmt == "xlsx")
