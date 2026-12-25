"""Writes the forecast email of an invented plant, as the public front page shows it."""

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import django
from django.apps import apps
from django.utils import translation

OUTPUT = Path(__file__).resolve().parents[1] / "web/src/features/public-site/example-mail.json"
COMMAND = "uv run --locked python scripts/generate_example_mail.py"
ZONE = ZoneInfo("Europe/Istanbul")
SENT_AT = datetime(2026, 12, 15, 9, tzinfo=ZONE)
FIRST_HOUR = 8
TODAY_MWH = (1.214, 8.367, 17.052, 22.481, 24.936, 23.108, 17.745, 9.273, 1.862)
TOMORROW_MWH = (1.846, 11.273, 21.418, 28.035, 30.692, 29.147, 23.386, 13.529, 2.941)
NAMES = {
    "en": ("Example Solar Plant", "Example Energy"),
    "tr": ("Örnek GES", "Örnek Enerji"),
}
_CARD = re.compile(
    r'<!\[endif\]-->\s*(<table role="presentation" class="mail-card".*</table>)\s*<!--\[if mso\]>',
    re.DOTALL,
)

_FONT = "font-family:Arial,Helvetica,sans-serif;"


def _day(day: date, energies: tuple[float, ...]) -> dict[str, object]:
    sunrise = datetime(day.year, day.month, day.day, FIRST_HOUR, tzinfo=ZONE)
    hours = [sunrise + timedelta(hours=index) for index in range(len(energies) + 1)]
    total = sum(energies)
    normal = {
        "intervals": [
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "energy_mwh": energy,
                "complete": True,
            }
            for start, end, energy in zip(hours[:-1], hours[1:], energies, strict=True)
        ],
        "daylight": {
            "energy_mwh": total,
            "partial_energy_mwh": total,
            "coverage_fraction": 1.0,
            "windows": [{"start": hours[0].isoformat(), "end": hours[-1].isoformat()}],
        },
    }
    return {
        "date": day.isoformat(),
        "slot_at": SENT_AT.isoformat(),
        "normal": normal,
        "outage": None,
    }


def _shown_on_a_page(html: str) -> str:
    """The card of the email: its links lead nowhere, the page keeps its own heading, and the font
    is named once."""
    found = _CARD.search(html)
    if found is None:
        raise ValueError("The email template has no card any more.")
    card = re.sub(r' (?:href|class)="[^"]*"', "", found[1])
    outside, inside = card.split(_FONT, 1)
    card = outside + _FONT + inside.replace(_FONT, "")
    card = re.sub(r"<(/?)h1\b", r"<\1p", card)
    return re.sub(r">\s+<", "><", card)


def example_mail(language: str) -> dict[str, str]:
    from pyracast.notifications.reminder_notice import reminder_footer
    from pyracast.notifications.rendering import ForecastMail, render_forecast

    plant, workspace = NAMES[language]
    today = SENT_AT.date()
    context: dict[str, object] = {
        "tenant_id": 1,
        "workspace_name": workspace,
        "region_id": 1,
        "plant_name": plant,
        "show_plant_id": False,
        "timezone": ZONE.key,
        "days": [_day(today, TODAY_MWH), _day(today + timedelta(days=1), TOMORROW_MWH)],
    }
    with translation.override(language):
        message = render_forecast(
            prepared_at=SENT_AT,
            report_context=context,
            stale=False,
            mail=ForecastMail(footer=reminder_footer(), plant_url="/"),
        )
    return {
        "subject": message["subject"],
        "attachment": message["attachment_name"],
        "html": _shown_on_a_page(message["html"]),
    }


def generate() -> str:
    mails = {language: example_mail(language) for language in NAMES}
    return json.dumps(mails, ensure_ascii=False, indent=4) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    if not apps.ready:
        os.environ["DJANGO_SETTINGS_MODULE"] = "pyracast.settings"
        django.setup()
    args.output.write_text(generate(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
