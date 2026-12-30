import json
from pathlib import Path


def credit_rows(language: str, *, historical: bool) -> list[tuple[str, str]]:
    fixed = json.loads(Path("web/src/lib/forecast-credits.json").read_text())
    rows = [("ECMWF", fixed["ecmwf"]), ("Google WeatherNext 3", fixed["access"])]
    if not historical:
        rows.append(("Google §4(b)", fixed["google"]))
    rows.extend(fixed["links"].items())
    rows.append(
        ("İşlenmiş veri", "https://pyracast.app/tr/veri-kaynaklari/")
        if language == "tr"
        else ("Processed data", "https://pyracast.app/data-sources/")
    )
    return rows
