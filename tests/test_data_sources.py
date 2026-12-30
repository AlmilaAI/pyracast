import ast
import json
from pathlib import Path

import pytest

from pyracast.openmeteo import access, client, ensemble_mean, satellite
from pyracast.openmeteo.series import Model
from pyracast.weather_centres.runs import CENTRE_SOURCES, HOSTED_MODELS, ROADS, Road, Source

WEB = Path("web/src")
CATALOGUE = WEB / "features/public-site/data-sources.json"


@pytest.mark.parametrize("language", ["en", "tr"])
def test_production_sources_have_exactly_one_credit(language: str) -> None:
    assert set(Source) == set(CENTRE_SOURCES) | set(HOSTED_MODELS) == set(ROADS)
    assert set(Road) == {road for roads in ROADS.values() for road in roads}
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
        if row["id"] == "google":
            assert row["links"]["dynamical.org"] == (
                "https://dynamical.org/catalog/google-weathernext3-forecast-15-day-0-1-degree-virtual/"
            )
        description = " ".join((row["name"], row[language], row.get("notice", ""), *row["links"]))
        assert all(term in description for term in visible[row["id"]])


def test_reserves_and_terrain_match_the_catalogue() -> None:
    from pyracast import epias
    from pyracast.openmeteo.public_store import named_run
    from pyracast.weather_centres.reading import cloud_layers, paid_clouds, roads, weathernext_files

    assert paid_clouds._MODEL == cloud_layers._DOMAIN == "ecmwf_ifs"
    assert weathernext_files._LEADS == 360
    assert roads.ADDRESSES == {
        (Source.ENSEMBLE, Road.AZURE): "https://ai4edataeuwest.blob.core.windows.net/ecmwf",
        (Source.ENSEMBLE, Road.GOOGLE): "https://storage.googleapis.com/ecmwf-open-data",
        (Source.ENSEMBLE, Road.AWS): "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
        (Source.MET_OFFICE, Road.AWS): (
            "https://met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com"
        ),
        (Source.MET_OFFICE, Road.AZURE): "https://ukmoeuwest.blob.core.windows.net/deterministic",
        (Source.CLOUD_LAYERS, Road.AWS): "https://openmeteo.s3.amazonaws.com",
        (Source.ICON, Road.DWD): "https://opendata.dwd.de/weather/nwp/v1/m/icon/p",
        (Source.WEATHERNEXT, Road.GOOGLE): (
            "https://wn.dynamical.org/chunks/weathernext_3_0_0_statistics"
        ),
    }
    assert roads.MET_OFFICE_FOLDERS == {
        Road.AWS: "global-deterministic-10km",
        Road.AZURE: "global/near-surface",
    }
    azure = "https://planetarycomputer.microsoft.com/api/sas/v1/token/"
    assert {
        (Source.ENSEMBLE, Road.AZURE): azure + "ai4edataeuwest/ecmwf",
        (Source.MET_OFFICE, Road.AZURE): azure + "ukmoeuwest/deterministic",
    } == roads.TOKEN_ADDRESSES
    assert {m: m.domains for m in Model} == {
        Model.ICON_GLOBAL: ("dwd_icon",),
        Model.GFS_GLOBAL: ("ncep_gfs013", "ncep_gfs025"),
        Model.ECMWF_IFS025: ("ecmwf_ifs025",),
        Model.ECMWF_AIFS025_SINGLE: ("ecmwf_aifs025_single",),
    }
    assert {m: (d.name, d.heights) for m, d in named_run._DOMAINS.items()} == {
        Model.ICON_GLOBAL: ("dwd_icon_global_native", ""),
        Model.GFS_GLOBAL: ("ncep_gfs013", ""),
        Model.ECMWF_IFS025: ("ecmwf_ifs025", ""),
        Model.ECMWF_AIFS025_SINGLE: ("ecmwf_aifs025_single", "ecmwf_ifs025"),
    }
    service = "https://seffaflik.epias.com.tr/electricity-service/v1"
    assert epias.AUTH_URL == "https://giris.epias.com.tr/cas/v1/tickets"
    assert service + "/generation/data" == epias.BASE_URL
    assert service + "/markets/data" == epias.PMS_URL
    assert service + "/markets/dam/data" == epias.DAY_AHEAD_URL
    assert service + "/markets/bpm/data" == epias.BALANCING_URL


def test_open_meteo_hosts_and_declared_endpoints() -> None:
    prefixes = {
        "forecast": "",
        "previous_runs": "previous-runs-",
        "single_runs": "single-runs-",
        "satellite": "satellite-",
        "ensemble": "ensemble-",
    }
    assert {e.value for e in client.Endpoint} == set(prefixes)
    assert {(r.value, e.value): host for (r, e), host in client.HOSTS.items()} == {
        **{
            (road, endpoint): customer + prefix + "api.open-meteo.com"
            for endpoint, prefix in prefixes.items()
            for road, customer in (("free", ""), ("paid", "customer-"))
        },
        ("store", "single_runs"): "openmeteo.s3.amazonaws.com",
        ("dwd", "single_runs"): "opendata.dwd.de",
    }


def test_unregistered_weather_inputs_require_catalogue_review() -> None:
    endpoints: set[str] = set()
    readers: set[str] = set()
    paths: set[str] = set()
    for area in ("weather_centres", "openmeteo"):
        for source in Path("src/pyracast", area).rglob("*.py"):
            tree = ast.parse(source.read_text())
            # The host registry also declares the unused generic forecast endpoint.
            for stmt in tree.body:
                if isinstance(stmt, ast.AnnAssign) and ast.unparse(stmt.target) == "HOSTS":
                    continue
                for node in ast.walk(stmt):
                    if (
                        isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Name)
                        and node.value.id == "Endpoint"
                    ):
                        endpoints.add(node.attr)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                        name = node.func.id.lstrip("_")
                        if name.startswith("read_") or "reserve" in name or "fallback" in name:
                            readers.add(node.func.id)
                        if source.name == "icon.py" and name == "read_place":
                            assert ast.unparse(node.args[1]) == "Model.ICON_GLOBAL"
                    if (
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and node.value.lstrip("/").startswith(("data/", "data_run/", "zarr/"))
                    ):
                        paths.add(node.value)
    assert endpoints == {"PREVIOUS_RUNS", "SINGLE_RUNS", "ENSEMBLE", "SATELLITE"}
    assert paths == {
        "/data/",
        "data/",
        "data_run/",
        "data/copernicus_dem90/static/lat_",
        "data/dwd_icon_global_native/static/grid.bin",
        "zarr/2026_to_present/",
    }
    assert readers == {
        "_read_clouds",
        "_read_hosted",
        "_read_renewal",
        "_read_versioned_point",
        "_read_weathernext",
        "read_weathernext",
        "_reserve_points",
        "_try_reserve",
        "read_apart",
        "read_bounded",
        "read_cloud_layers",
        "read_ensemble",
        "read_icon",
        "read_met_office",
        "read_paid_clouds",
        "read_place",
        "read_run",
        "read_run_apart",
        "read_runs_apart",
        "read_site",
        "read_weathernext_files",
        "reserve_from",
        "reserve_open",
        "read_named_runs",
    }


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
