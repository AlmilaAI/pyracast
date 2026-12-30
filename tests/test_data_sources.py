import json
from pathlib import Path

from pyracast.openmeteo import ensemble_mean, satellite
from pyracast.openmeteo.series import Model
from pyracast.weather_centres.runs import CENTRE_SOURCES, HOSTED_MODELS, Source

WEB = Path(__file__).resolve().parents[1] / "web"
CENTRE_PRODUCTS = {
    Source.ENSEMBLE: "ecmwf_ensemble",
    Source.MET_OFFICE: "met_office",
    Source.CLOUD_LAYERS: "ecmwf_ifs",
    Source.ICON: "icon_global",
    Source.WEATHERNEXT: "weathernext3",
}


def test_every_source_we_read_stands_once_on_the_public_page() -> None:
    catalogue = json.loads((WEB / "src/features/public-site/data-sources.json").read_text())
    read = {
        *(CENTRE_PRODUCTS[source] for source in CENTRE_SOURCES),
        *HOSTED_MODELS.values(),
        *Model,
        *satellite.LIGHT_MODELS,
        ensemble_mean.MODEL,
        "copernicus_dem90",
        "open_meteo",
        "epias",
    }
    named = [product for row in catalogue["sources"] for product in row["products"]]
    assert sorted(named) == sorted(read)
