from dataclasses import dataclass
from datetime import date, datetime, timedelta

from django.utils.translation import get_language
from django.utils.translation import gettext as _

from pyracast.local_time import local_day_bounds
from pyracast.xlsx import FactRow, FactsSheet, text

ACCESS = "Google WeatherNext 3 · dynamical.org / Open-Meteo (ensemble mean)"
GOOGLE = (
    "© 2024-6 Google LLC, whose machine learning models were used to create the experimental "
    "data made available under the following licence terms "
    "https://storage.googleapis.com/weathernext-public/terms-of-use.pdf. "
    "This data is intended for experimental modelling only and is not intended, validated, "
    "or approved for real world use."
)
ECMWF = (
    "This service is based on data and products of the European Centre for Medium-Range "
    "Weather Forecasts (ECMWF)"
)
LINKS = (
    ("Weather data by Open-Meteo.com", "https://open-meteo.com/"),
    ("Source www.ecmwf.int", "https://www.ecmwf.int/"),
    ("ECMWF terms", "https://apps.ecmwf.int/datasets/licences/general/"),
    ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/"),
)


def archived_weather(day: date, timezone: str, now: datetime) -> bool:
    # Allow one full hour after the last interval, including on clock-change days.
    _, end = local_day_bounds(day, timezone)
    return now >= end + timedelta(hours=1)


@dataclass(frozen=True)
class ForecastCredits:
    processed: str
    catalogue: tuple[str, str]
    google: str
    access: str = ACCESS
    ecmwf: str = ECMWF
    links: tuple[tuple[str, str], ...] = LINKS

    def facts(self) -> tuple[FactRow, ...]:
        rows = [("ECMWF", self.ecmwf), ("Google WeatherNext 3", self.access)]
        if self.google:
            rows.append(("Google §4(b)", self.google))
        rows.extend(self.links)
        rows.append((self.processed, self.catalogue[1]))
        return tuple(FactRow(label, text(value)) for label, value in rows)


def forecast_credits(*, historical: bool = False, language: str | None = None) -> ForecastCredits:
    tr = (language or get_language()) == "tr"
    return ForecastCredits(
        "İşlenmiş veri" if tr else "Processed data",
        ("Veri kaynaklar\u0131", "https://pyracast.app/tr/veri-kaynaklari/")
        if tr
        else ("Data sources", "https://pyracast.app/data-sources/"),
        "" if historical else GOOGLE,
    )


def credit_sheet(*, historical: bool = False) -> FactsSheet:
    return FactsSheet(
        name=_("About"),
        header=(_("Detail"), _("Value")),
        facts=forecast_credits(historical=historical).facts(),
    )
