import re
from base64 import b64decode
from datetime import UTC, date, datetime, timedelta, timezone
from html import unescape
from io import BytesIO
from itertools import pairwise
from math import nextafter
from typing import cast
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from django.utils import translation
from openpyxl import load_workbook

from pyracast.local_time import local_day_bounds
from pyracast.notifications.formats import energy_number, file_name, utc_offset
from pyracast.notifications.presentation import present_report
from pyracast.notifications.rendering import ForecastMail, render_forecast
from pyracast.solar import daylight_window

START = datetime(2026, 11, 15, 8, tzinfo=UTC)
PLANT_URL = "https://testserver/app/w/3/plants/9/forecast/"
SOURCE_WORDS = ("Estimated", "estimate", "Source", "Gerçekleşen", "öngörü", "Kaynak")


def interval(hour: int, energy: float | None, coverage: float = 1) -> dict[str, object]:
    return {
        "start": (START + timedelta(hours=hour)).isoformat(),
        "end": (START + timedelta(hours=hour + 1)).isoformat(),
        "energy_mwh": energy,
        "partial_energy_mwh": energy or 0,
        "coverage_fraction": coverage,
        "complete": energy is not None,
        "ghi_wm2": None if energy is None else energy * 1000,
    }


def payload(*, missing: bool = False, total: float = 2.5) -> dict[str, object]:
    rows = [interval(0, total), interval(1, None if missing else 0, 0 if missing else 1)]
    return {
        "intervals": rows,
        "daylight": {
            "energy_mwh": None if missing else total,
            "partial_energy_mwh": total,
            "energy_kwh_m2": None if missing else total,
            "partial_energy_kwh_m2": total,
            "coverage_fraction": 0.5 if missing else 1.0,
            "windows": [
                {"start": START.isoformat(), "end": (START + timedelta(hours=2)).isoformat()}
            ],
        },
    }


def empty() -> dict[str, object]:
    data = payload(missing=True)
    cast(dict[str, object], data["daylight"]).update(partial_energy_mwh=0, coverage_fraction=0)
    return data


def day_row(
    day: str,
    normal: dict[str, object] | None,
    outage: dict[str, object] | None = None,
    status: str | None = None,
) -> dict[str, object]:
    return {
        "date": day,
        "slot_at": START.isoformat() if normal is not None else None,
        "normal": normal,
        "outage": outage,
        "outage_status": status,
        "other": {"assumption": "no_outage", "result": normal}
        if outage and status != "unknown_impact"
        else None,
    }


def context(
    normal: dict[str, object] | None,
    outage: dict[str, object] | None = None,
    *,
    today: dict[str, object] | None = None,
    status: str | None = None,
) -> dict[str, object]:
    return {
        "tenant_id": 3,
        "workspace_name": "Delta",
        "show_plant_id": False,
        "region_id": 9,
        "plant_id": 1,
        "plant_name": "Example solar plant",
        "timezone": "Europe/Istanbul",
        "days": [
            day_row("2026-11-15", today if today is not None else payload(total=1.25)),
            day_row("2026-11-16", normal, outage, status if outage else None),
        ],
    }


def rendered(
    source: dict[str, object],
    language: str = "en",
    *,
    prepared_at: datetime = START,
    stale: bool = False,
    edition: str | None = None,
) -> dict[str, str]:
    with translation.override(language):
        return render_forecast(
            prepared_at=prepared_at,
            report_context=source,
            stale=stale,
            mail=ForecastMail(footer="Footer text", plant_url=PLANT_URL, edition=edition),
        )


def workbook_text(message: dict[str, str]) -> str:
    book = load_workbook(BytesIO(b64decode(message["attachment_base64"])))
    return " ".join(str(cell.value) for sheet in book.worksheets for row in sheet for cell in row)


def test_electricity_report_distinguishes_known_zero_and_missing_outage() -> None:
    normal, outage = payload(), payload(missing=True)
    report = present_report(context(normal, outage), prepared_at=START, stale=False)
    day = report.days[1]
    assert report.unit == "MWh"
    assert day.day == date(2026, 11, 16)
    assert day.total == 2.5
    assert day.outage_total is None
    assert day.outage_partial == 2.5
    assert day.coverage == 1
    assert day.outage_coverage == 0.5
    assert day.intervals[1].energy == 0
    assert day.intervals[1].outage_energy is None
    assert day.intervals[1].complete
    assert not day.intervals[1].outage_complete
    assert day.has_outage


def test_a_missing_day_has_no_figures() -> None:
    source = context(None)
    report = present_report(source, prepared_at=START, stale=False)
    assert report.days[1].slot_at is None
    assert not report.stale
    assert report.days[1].total is None
    assert report.days[1].coverage is None
    assert report.days[1].intervals == ()


def test_partial_interval_preserves_covered_energy_without_claiming_completeness() -> None:
    data = payload(missing=True)
    row = cast(list[dict[str, object]], data["intervals"])[1]
    row.update(partial_energy_mwh=1.25, coverage_fraction=0.5)
    report = present_report(context(data), prepared_at=START, stale=False)
    assert report.days[1].intervals[1].energy == 1.25
    assert not report.days[1].intervals[1].complete


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_fresh_forecast_omits_data_timestamps_and_stale_notice(
    language: str,
) -> None:
    today = payload()
    today["provenance"] = {
        "source_kind": "mixed",
        "collected_at": (START + timedelta(minutes=1)).isoformat(),
        "oldest_collected_at": (START - timedelta(hours=30)).isoformat(),
        "source_snapshots": [
            {
                "snapshot_id": 13,
                "source_kind": "estimated_actuals",
                "collected_at": (START + timedelta(minutes=1)).isoformat(),
            },
            {
                "snapshot_id": 11,
                "source_kind": "forecast",
                "collected_at": (START - timedelta(hours=30)).isoformat(),
            },
        ],
    }
    message = rendered(context(payload(), today=today), language, prepared_at=START)
    for part in (message["body"], message["html"]):
        assert ("Forecast data" if language == "en" else "Tahmin verisi") not in part
        assert "11:01" not in part
        assert ("Last update" if language == "en" else "Son güncelleme") not in part
    assert "Updated" not in message["body"] + message["html"]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_a_stale_forecast_shows_last_update_in_one_notice(
    language: str,
) -> None:
    message = rendered(context(payload()), language, stale=True)
    sentence, line = {
        "en": ("Showing the previous forecast.", "Last update: 15 Nov 2026, 11:00"),
        "tr": (
            "Önceki tahmin gösteriliyor.",
            "Son güncelleme: 15 Kas\u0131m 2026, 11:00",
        ),
    }[language]
    assert '<td class="mail-notice"' in message["html"]
    assert f"<strong>{sentence}</strong> {line}</td>" in message["html"]
    assert f"{sentence} {line}\n" in message["body"]
    assert f"{sentence} {line}" in workbook_text(message)


@pytest.mark.parametrize("source_kind", ["estimated_actuals", "mixed"])
@pytest.mark.parametrize("language", ["en", "tr"])
def test_no_part_of_the_mail_says_how_a_figure_is_composed(source_kind: str, language: str) -> None:
    today = payload()
    today["provenance"] = {"source_kind": source_kind}
    cast(list[dict[str, object]], today["intervals"])[0]["source_kinds"] = [
        "estimated_actuals",
        "forecast",
    ]
    message = rendered(context(payload(), today=today), language)
    for text in (message["body"], message["html"], workbook_text(message)):
        for word in SOURCE_WORDS:
            assert word not in text
    word = "Forecast" if language == "en" else "Tahmin"
    assert f"{word} (MWh)" in workbook_text(message)


@pytest.mark.parametrize(
    ("language", "tomorrow", "today", "number", "words"),
    [
        (
            "en",
            "Tomorrow · Mon 16 Nov 2026",
            "Today&#x27;s forecast · Sunday 15 November 2026",
            "1,284.25",
            (
                "Tomorrow · Mon 16 Nov 2026: 1,284.25 MWh",
                "Today's forecast · Sunday 15 November 2026: 1.25 MWh",
            ),
        ),
        (
            "tr",
            "Yar\u0131n · 16 Kas\u0131m 2026 Pazartesi",
            "Bugünün tahmini · 15 Kas\u0131m 2026 Pazar",
            "1.284,25",
            (
                "Yar\u0131n · 16 Kas\u0131m 2026 Pazartesi: 1.284,25 MWh",
                "Bugünün tahmini · 15 Kas\u0131m 2026 Pazar: 1,25 MWh",
            ),
        ),
    ],
)
def test_tomorrow_leads_with_two_grouped_decimals_and_today_follows(
    language: str, tomorrow: str, today: str, number: str, words: tuple[str, str]
) -> None:
    message = rendered(context(payload(total=1284.254)), language)
    html, body = message["html"], message["body"]
    assert html.index(tomorrow) < html.index(today)
    font = "font-family:Arial,Helvetica,sans-serif;"
    assert (
        f'>{number}&nbsp;<span style="{font}font-size:18px;font-weight:normal;">MWh</span>' in html
    )
    assert f'<span style="{font}font-size:15px;font-weight:normal;">MWh</span>' in html
    assert body.index(words[0]) < body.index(words[1])
    assert html.count("<h1") == 1
    assert ">Example solar plant</h1>" in html


@pytest.mark.parametrize(
    ("kind", "language", "subject"),
    [
        ("usual", "en", "Example solar plant: forecast for Mon 16 Nov"),
        ("usual", "tr", "Example solar plant: 16 Kas\u0131m Pazartesi üretim tahmini"),
        ("incomplete", "en", "Example solar plant: forecast for Mon 16 Nov is incomplete"),
        ("incomplete", "tr", "Example solar plant: 16 Kas\u0131m Pazartesi tahmini eksik"),
        ("missing", "en", "Example solar plant: no forecast for Mon 16 Nov in this email"),
        (
            "missing",
            "tr",
            "Example solar plant: bu e-postada 16 Kas\u0131m Pazartesi tahmini yok",
        ),
    ],
)
def test_the_subject_names_the_plant_first_and_tomorrows_state(
    kind: str, language: str, subject: str
) -> None:
    tomorrow = {"incomplete": payload(missing=True), "missing": empty()}.get(kind, payload())
    source = context(tomorrow)
    source["plant_name"] = "Example  solar\nplant"
    message = rendered(source, language)
    subject += " · Delta"
    assert message["subject"] == subject
    assert message.get("attachment_name") == (
        None if kind == "missing" else "example-solar-plant-2026-11-16.xlsx"
    )
    assert f'aria-label="{subject}"' in message["html"]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_clock_of_an_updated_forecast_names_only_its_file(language: str) -> None:
    regular = rendered(context(payload()), language)
    updated = rendered(context(payload()), language, edition="12:10")
    assert regular["attachment_name"] == "example-solar-plant-2026-11-16.xlsx"
    assert updated["attachment_name"] == "example-solar-plant-2026-11-16-1210.xlsx"
    assert (updated["subject"], updated["body"]) == (regular["subject"], regular["body"])


@pytest.mark.parametrize(
    ("case", "language", "figure", "note"),
    [
        (
            "included",
            "en",
            "1.00",
            "Without an outage: 2.50\u00a0MWh",
        ),
        (
            "included",
            "tr",
            "1,00",
            "Kesintisiz: 2,50\u00a0MWh",
        ),
        (
            "unknown",
            "en",
            "2.50",
            "An outage of unknown effect is not included.</p>",
        ),
        (
            "unknown",
            "tr",
            "2,50",
            "Etkisi bilinmeyen kesinti dahil değildir.</p>",
        ),
        ("excluded", "en", "2.50", "The recorded outage is not included in this figure.</p>"),
        ("excluded", "tr", "2,50", "Kay\u0131tl\u0131 kesinti bu rakama dahil değildir.</p>"),
    ],
)
def test_a_recorded_outage_is_stated_under_the_figure(
    case: str, language: str, figure: str, note: str
) -> None:
    outage = payload(total=1.0) if case != "excluded" else payload(missing=True)
    source = context(
        payload(), outage, status="unknown_impact" if case == "unknown" else "estimated"
    )
    message = rendered(source, language)
    assert f">{figure}&nbsp;<span" in message["html"]
    assert note in message["html"]
    assert note.replace("\u00a0", " ").removesuffix("</p>") in message["body"]
    for removed in ("Normal operation", "With reported outage", "Normal çal\u0131şma", "scenario"):
        assert removed not in message["html"]


@pytest.mark.parametrize(
    ("language", "incomplete", "missing"),
    [
        (
            "en",
            "Data is missing for part of the day, so no daily total is given.",
            "No forecast data for this day.",
        ),
        (
            "tr",
            "Günün bir bölümünde veri eksik, bu yüzden günlük toplam verilmedi.",
            "Bu gün için tahmin verisi yok.",
        ),
    ],
)
def test_a_day_without_a_total_shows_a_sentence_and_no_partial_sum(
    language: str, incomplete: str, missing: str
) -> None:
    message = rendered(context(payload(missing=True), today=empty()), language)
    for part in (message["html"], message["body"]):
        assert incomplete in part
        assert missing in part
        assert "2.50 MWh" not in part
        assert "2,50 MWh" not in part
        assert "2.50&nbsp;" not in part
        assert "2,50&nbsp;" not in part
        assert "coverage" not in part
        assert "Partial" not in part
        assert "Unavailable" not in part


@pytest.mark.parametrize(
    ("language", "promise"),
    [
        ("en", "no daily total is given. If it is completed by 15:24, a new email follows."),
        ("tr", "toplam verilmedi. 15:24 öncesinde tamamlan\u0131rsa yeni e-posta gelir."),
    ],
)
def test_only_an_incomplete_tomorrow_says_by_when_a_new_email_follows(
    language: str, promise: str
) -> None:
    source = context(payload(missing=True), today=payload(missing=True))
    assert promise not in unescape(rendered(source, language)["html"])
    source["later_mail_by"] = "2026-11-15T12:24:00+00:00"
    message = rendered(source, language)
    for part in (unescape(message["html"]), message["body"]):
        assert part.count(promise) == 1


@pytest.mark.parametrize(
    ("in_preparation", "language", "sentence", "label"),
    [
        (
            True,
            "en",
            "Tomorrow's forecast is being prepared. If it is ready by 15:24, we will email "
            "you again.",
            "Open plant in Pyracast",
        ),
        (
            True,
            "tr",
            "Yar\u0131n\u0131n tahmini haz\u0131rlan\u0131yor. "
            "15:24 öncesinde haz\u0131r olursa yeniden e-posta göndeririz.",
            "Santrali Pyracast&#x27;te aç",
        ),
        (
            False,
            "en",
            "This email has no forecast for tomorrow; the latest is in Pyracast. "
            "If it is ready by 15:24, we will email you again.",
            "Open plant in Pyracast",
        ),
        (
            False,
            "tr",
            "Bu e-postada yar\u0131n\u0131n tahmini yok; en güncel hâli Pyracast'te. "
            "15:24 öncesinde haz\u0131r olursa yeniden e-posta göndeririz.",
            "Santrali Pyracast&#x27;te aç",
        ),
    ],
)
def test_without_any_data_the_mail_has_no_figure_and_no_file(
    in_preparation: bool, language: str, sentence: str, label: str
) -> None:
    source = context(empty(), today=empty())
    source["in_preparation"] = in_preparation
    source["later_mail_by"] = "2026-11-15T12:24:00+00:00"
    message = rendered(source, language)
    assert "attachment_base64" not in message
    assert "attachment_name" not in message
    assert sentence in unescape(message["html"])
    assert sentence in message["body"]
    assert f'<a href="{PLANT_URL}" ' in message["html"]
    assert f">{label}</a>" in message["html"]
    assert f"{PLANT_URL}\n" in message["body"]
    assert "MWh" not in message["html"] + message["body"]
    assert "Excel" not in message["html"] + message["body"]


@pytest.mark.parametrize("today", [None, "empty"], ids=["with today", "without today"])
def test_a_mail_after_the_last_update_promises_no_other_and_carries_no_file(
    today: str | None,
) -> None:
    message = rendered(context(None, today=empty() if today else None))
    for part in (unescape(message["html"]), message["body"]):
        assert "This email has no forecast for tomorrow; the latest is in Pyracast." in part
        assert "email you again" not in part
        assert ("Today's forecast" in part) is (today is None)
    assert "attachment_name" not in message


def test_what_a_missing_tomorrow_waits_for_has_its_link_beside_todays_figure() -> None:
    link = "https://testserver/app/w/3/plants/9/settings/"
    source = context(None)
    source["missing_forecast"] = {
        "text": "Check the technical details; the forecast is waiting for them.",
        "link_label": "Open technical details",
        "link": link,
    }

    message = rendered(source)

    assert "Today's forecast" in message["body"]
    assert f"waiting for them.\nOpen technical details:\n{link}\n" in message["body"]
    assert message["html"].count(f'href="{link}"') == 1


@pytest.mark.parametrize(
    ("previous", "language", "line"),
    [
        (3.456, "en", "In the previous email: 3.46 MWh"),
        (3.456, "tr", "Önceki e-postada: 3,46 MWh"),
        (2.501, "en", None),
        (None, "en", None),
    ],
    ids=["other", "other in Turkish", "same shown figure", "unknown"],
)
def test_an_updated_mail_says_what_the_total_was(
    previous: float | None, language: str, line: str | None
) -> None:
    source = context(payload())
    source["previous_total_mwh"] = previous
    message = rendered(source, language)
    html = unescape(message["html"]).replace("\u00a0", " ")
    for part in (html, message["body"]):
        if line is None:
            assert "previous email" not in part
        else:
            assert part.index("2.50" if language == "en" else "2,50") < part.index(line)
            assert part.index(line) < part.index("Today" if language == "en" else "Bugünün")


def solar_day(
    day: date,
    zone: str = "Europe/Istanbul",
    *,
    minutes: int = 60,
    energy: float = 1.5,
    without_forecast: tuple[str, ...] = (),
) -> dict[str, object]:
    """The whole local day of a plant at 38° N, 34° E, zero in the dark."""
    start, end = local_day_bounds(day, zone)
    windows = daylight_window(day, zone, 38, 34).windows
    step = timedelta(minutes=minutes)
    rows = []
    while start < end:
        clock = start.astimezone(ZoneInfo(zone)).strftime("%H:%M")
        lit = any(start < right and start + step > left for left, right in windows)
        value = None if clock in without_forecast else energy if lit else 0.0
        rows.append(
            {
                "start": start.isoformat(),
                "end": (start + step).isoformat(),
                "energy_mwh": value,
                "coverage_fraction": 0 if value is None else 1,
                "complete": value is not None,
            }
        )
        start += step
    gap = bool(without_forecast)
    total = sum(cast(float, row["energy_mwh"] or 0) for row in rows)
    return {
        "resolution_minutes": minutes,
        "intervals": rows,
        "daylight": {
            "energy_mwh": None if gap else total,
            "partial_energy_mwh": total,
            "coverage_fraction": 0.9 if gap else 1.0,
            "windows": [
                {"start": left.isoformat(), "end": right.isoformat()} for left, right in windows
            ],
        },
    }


def tomorrow_message(
    day: date,
    normal: dict[str, object],
    outage: dict[str, object] | None = None,
    *,
    zone: str = "Europe/Istanbul",
) -> dict[str, str]:
    source = context(normal, outage, status="estimated")
    source["timezone"] = zone
    days = cast(list[dict[str, object]], source["days"])
    days[0]["date"] = (day - timedelta(days=1)).isoformat()
    days[1]["date"] = day.isoformat()
    return rendered(source)


def body_hours(message: dict[str, str]) -> list[tuple[str, str]]:
    """Each hour with its forecast; the other figure of a day with an outage follows it."""
    return re.findall(r"^(\d\d:\d\d)  (\S+)(?:  \S+)?$", message["body"], re.MULTILINE)


def tomorrow_file(
    day: date,
    normal: dict[str, object],
    outage: dict[str, object] | None = None,
    *,
    zone: str = "Europe/Istanbul",
) -> dict[str, list[tuple[object, ...]]]:
    """What the attached file lists of tomorrow under each heading: from, to and values."""
    message = tomorrow_message(day, normal, outage, zone=zone)
    book = load_workbook(BytesIO(b64decode(message["attachment_base64"])))
    listed: dict[str, list[tuple[object, ...]]] = {}
    heading, block = "", None
    for first, second, *values in book.worksheets[0].iter_rows(values_only=True):
        if first in ("Hourly values", "15-minute values"):
            heading = str(first)
            listed[heading] = []
        elif heading and isinstance(first, datetime):
            if second is None:
                block = first.date()
            elif block == day:
                assert isinstance(second, datetime)
                listed[heading].append((f"{first:%H:%M}", f"{second:%H:%M}", *values))
    return listed


@pytest.mark.parametrize(
    ("day", "zone", "first", "last"),
    [
        (date(2026, 12, 25), "Europe/Istanbul", 7, 17),
        (date(2026, 6, 21), "Europe/Istanbul", 5, 20),
        (date(2026, 3, 29), "Europe/Berlin", 5, 18),
        (date(2026, 10, 25), "Europe/Berlin", 5, 15),
    ],
    ids=["winter", "summer", "23 hours", "25 hours"],
)
def test_the_file_lists_only_the_daylight_hours_of_tomorrow(
    day: date, zone: str, first: int, last: int
) -> None:
    hours = tomorrow_file(day, solar_day(day, zone), zone=zone)["Hourly values"]
    assert hours == [(f"{hour:02}:00", f"{hour + 1:02}:00", 1.5) for hour in range(first, last + 1)]


@pytest.mark.parametrize("clock", ["07:00", "12:00", "17:00"])
def test_a_daylight_hour_without_a_forecast_stays_and_is_empty(clock: str) -> None:
    day = date(2026, 12, 25)
    normal = solar_day(day, without_forecast=(clock,))
    hours = tomorrow_file(day, normal)["Hourly values"]
    assert len(hours) == 11
    assert [begin for begin, _, energy in hours if energy is None] == [clock]
    listed = body_hours(tomorrow_message(day, normal))
    assert len(listed) == 11
    assert [begin for begin, energy in listed if energy == "—"] == [clock]


def _with_energy(payload: dict[str, object], energies: dict[str, float]) -> dict[str, object]:
    for row in cast(list[dict[str, object]], payload["intervals"]):
        start = datetime.fromisoformat(cast(str, row["start"]))
        clock = start.astimezone(ZoneInfo("Europe/Istanbul")).strftime("%H:%M")
        row["energy_mwh"] = energies.get(clock, row["energy_mwh"])
    return payload


def test_the_hours_start_and_end_with_one_that_does_not_read_zero() -> None:
    day = date(2026, 12, 25)
    faint = {"07:00": 0.0004, "08:00": 0.0005, "12:00": 0.0, "16:00": 0.0, "17:00": 0.0004}
    normal = _with_energy(solar_day(day), faint)
    message = tomorrow_message(day, normal)
    listed = body_hours(message)
    assert [clock for clock, _ in listed] == [f"{hour:02}:00" for hour in range(8, 16)]
    assert dict(listed) | {"08:00": "0.001", "12:00": "0.000"} == dict(listed)
    hours = tomorrow_file(day, normal)["Hourly values"]
    assert [(begin, f"{energy:.3f}") for begin, _, energy in hours] == listed
    total = tomorrow_message(day, solar_day(day))["body"].splitlines()
    assert (
        [line for line in message["body"].splitlines() if "16.50 MWh" in line]
        == [line for line in total if "16.50 MWh" in line]
        != []
    )


def test_the_quarters_start_and_end_with_one_that_does_not_read_zero() -> None:
    day = date(2026, 12, 25)
    faint = {"07:45": 0.0004, "12:00": 0.0, "17:00": 0.0, "17:15": 0.0004}
    listed = tomorrow_file(day, _with_energy(solar_day(day, minutes=15, energy=0.25), faint))
    quarters = listed["15-minute values"]
    assert (quarters[0], quarters[-1]) == (("08:00", "08:15", 0.25), ("16:45", "17:00", 0.25))
    assert ("12:00", "12:15", 0) in quarters
    hours = listed["Hourly values"]
    assert (hours[0][0], hours[-1][0]) == ("08:00", "16:00")


def test_a_stop_at_the_edge_of_the_day_keeps_its_hours_as_zero() -> None:
    day = date(2026, 12, 25)
    faint = {"07:00": 0.0004}
    stopped = {"07:00": 0.0, "08:00": 0.0, "09:00": 0.0}
    normal = _with_energy(solar_day(day), faint)
    outage = _with_energy(solar_day(day), stopped)
    assert body_hours(tomorrow_message(day, normal, outage))[:3] == [
        ("08:00", "0.000"),
        ("09:00", "0.000"),
        ("10:00", "1.500"),
    ]
    assert tomorrow_file(day, normal, outage)["Hourly values"][0] == ("08:00", "09:00", 0, 1.5)


def test_an_hour_that_only_the_other_figure_fills_is_listed_in_mail_and_file() -> None:
    day = date(2026, 12, 25)
    evening = {"17:00": 0.0}
    stopped = _with_energy(solar_day(day), evening)
    message = tomorrow_message(day, solar_day(day), stopped)
    assert re.search(r"^17:00  0\.000  1\.500$", message["body"], re.MULTILINE)
    assert "Hour  Forecast (MWh)  Without an outage (MWh)" in message["body"]
    assert tomorrow_file(day, solar_day(day), stopped)["Hourly values"][-1] == (
        "17:00",
        "18:00",
        0,
        1.5,
    )


def test_a_stopped_daylight_hour_stays_in_the_file_as_zero() -> None:
    day = date(2026, 12, 25)
    hours = tomorrow_file(day, solar_day(day), solar_day(day, energy=0))["Hourly values"]
    assert len(hours) == 11
    assert {(stopped, without) for *_, stopped, without in hours} == {(0, 1.5)}


def test_the_file_lists_only_the_daylight_quarters_of_a_quarter_hour_plant() -> None:
    day = date(2026, 12, 25)
    listed = tomorrow_file(day, solar_day(day, minutes=15, energy=0.25))
    minutes = range(7 * 60 + 45, 17 * 60 + 31, 15)
    edges = [f"{minute // 60:02}:{minute % 60:02}" for minute in minutes]
    assert listed["15-minute values"] == [(*pair, 0.25) for pair in pairwise(edges)]
    hours = listed["Hourly values"]
    assert (hours[0], hours[-1]) == (("07:00", "08:00", 0.25), ("17:00", "18:00", 0.5))


def test_a_quarter_outside_the_daylight_is_not_listed_even_with_energy() -> None:
    day = date(2026, 12, 25)
    normal = solar_day(day, minutes=15, energy=0.25)
    dark = cast(list[dict[str, object]], normal["intervals"])[30]
    dark["energy_mwh"] = 0.01
    listed = tomorrow_file(day, normal)
    assert listed["15-minute values"][0] == ("07:45", "08:00", 0.25)
    assert listed["Hourly values"][0] == ("07:00", "08:00", 0.26)


def test_a_day_without_a_forecast_or_daylight_lists_no_zeros() -> None:
    day = date(2026, 12, 25)
    dark = solar_day(day, energy=0)
    cast(dict[str, object], dark["daylight"])["windows"] = []
    assert tomorrow_file(day, dark)["Hourly values"] == []
    assert "attachment_base64" not in rendered(context(None))


def test_the_only_link_opens_the_plants_forecast_for_tomorrow() -> None:
    address = f"{PLANT_URL}?date=2026-11-16"
    message = rendered(context(payload()))
    html = message["html"]
    assert html.count("href=") == 1
    assert f'href="{address.replace("&", "&amp;")}"' in html
    assert ">Open forecast in Pyracast</a>" in html
    assert "Or copy this link" not in html
    assert message["body"].count("http") == 1
    assert f"Open forecast in Pyracast:\n{address}\n" in message["body"]


def test_the_mail_follows_the_frame_and_stays_small() -> None:
    html = rendered(context(payload()))["html"]
    assert len(html.encode()) < 15_000
    for meta in (
        '<meta name="color-scheme" content="light dark">',
        '<meta name="supported-color-schemes" content="light dark">',
        '<meta name="format-detection" content="telephone=no,date=no,address=no,email=no">',
        '<meta name="x-apple-disable-message-reformatting">',
    ):
        assert meta in html
    assert '<div role="article" aria-roledescription="email"' in html
    assert 'lang="en" dir="ltr">' in html
    assert ">pyracast</td>" in html
    assert "@media (prefers-color-scheme: dark)" in html
    assert "<!--[if mso]>" in html
    assert "<img" not in html
    assert "src=" not in html
    assert "url(" not in html
    assert "text-transform" not in html
    assert "#475569" not in html
    assert "attached Excel" not in html
    assert 'class="mail-button"' not in html
    assert (
        f'<a href="{PLANT_URL}?date=2026-11-16" style="font-family:Arial,Helvetica,sans-serif;'
        'font-size:16px;color:#09383a;text-decoration:underline;">Open forecast in Pyracast</a>'
    ) in html


@pytest.mark.parametrize(
    ("offset", "text"),
    [
        (timedelta(hours=3), "UTC+3"),
        (timedelta(hours=5, minutes=30), "UTC+5:30"),
        (timedelta(hours=-4), "UTC-4"),
        (timedelta(0), "UTC+0"),
    ],
)
def test_the_offset_is_written_in_hours_and_only_needed_minutes(
    offset: timedelta, text: str
) -> None:
    assert utc_offset(datetime(2026, 11, 25, 16, 2, tzinfo=timezone(offset))) == text


@pytest.mark.parametrize(
    ("plant", "edition", "name"),
    [
        ("Karap\u0131nar GES", None, "karapinar-ges-2026-11-26.xlsx"),
        ("İĞNE ŞÜÖÇ \u0131ğşüöç", "07:30", "igne-suoc-igsuoc-2026-11-26-0730.xlsx"),
        ("  Plant / Ünit #2 — East  ", None, "plant-unit-2-east-2026-11-26.xlsx"),
        ("太陽", None, "plant-2026-11-26.xlsx"),
        ("\u212a", None, "k-2026-11-26.xlsx"),
        ("Stra\u00dfe \u212aelvin", None, "stra-e-kelvin-2026-11-26.xlsx"),
        ("a" * 39 + " b", None, f"{'a' * 24}-2026-11-26.xlsx"),
    ],
)
def test_the_file_name_is_a_lower_case_ascii_slug_of_the_plant(
    plant: str, edition: str | None, name: str
) -> None:
    from pyracast.plants.report_identity import MailIdentity

    assert (
        file_name(
            MailIdentity(3, "Delta", 9, plant, show_plant_id=False), date(2026, 11, 26), edition
        )
        == name
    )
    assert file_name(
        MailIdentity(3, "Delta", 9, plant, show_plant_id=True), date(2026, 11, 26), edition
    ) == name.replace("-2026-11-26", "-9-2026-11-26")


@pytest.mark.parametrize(
    ("value", "en", "tr"),
    [
        (3.2994, "3.30", "3,30"),
        (2500.0, "2,500.00", "2.500,00"),
        (-0.001, "0.00", "0,00"),
        (1e26, f"100{',000' * 8}.00", f"100{'.000' * 8},00"),
    ],
)
def test_energy_is_rounded_to_two_grouped_decimals(value: float, en: str, tr: str) -> None:
    for language, text in (("en", en), ("tr", tr)):
        with translation.override(language):
            assert energy_number(value) == text


@pytest.mark.parametrize(
    ("value", "scale", "decimals", "en", "tr"),
    [
        (3.4567, 1000, 0, "3,457", "3.457"),
        (0.13684, 1000, 1, "136.8", "136,8"),
        (4.5674, 1, 3, "4.567", "4,567"),
        (1.001, 1000, 0, "1,001", "1.001"),
    ],
)
def test_energy_number_scales_and_rounds_to_policy_decimals(
    value: float, scale: int, decimals: int, en: str, tr: str
) -> None:
    for language, text in (("en", en), ("tr", tr)):
        with translation.override(language):
            assert energy_number(value, scale=scale, decimals=decimals) == text


def stored_cells(message: dict[str, str], references: tuple[str, ...]) -> list[str]:
    archive = ZipFile(BytesIO(b64decode(message["attachment_base64"])))
    sheet = archive.read("xl/worksheets/sheet1.xml").decode()
    cells = dict(re.findall(r'<c r="([A-Z]+[0-9]+)"[^>]*><v>([^<]*)</v>', sheet))
    return [cells[reference] for reference in references]


@pytest.mark.parametrize(
    ("language", "below", "figure", "without", "cells", "totals"),
    [
        ("en", False, "24.13", "30.13", ["24.13", "30.13"], [24.13, 30.13]),
        ("tr", False, "24,13", "30,13", ["24.13", "30.13"], [24.13, 30.13]),
        ("en", True, "24.12", "30.12", ["24.12", "30.12"], [24.12, 30.12]),
        ("tr", True, "24,12", "30,12", ["24.12", "30.12"], [24.12, 30.12]),
    ],
)
def test_a_half_cent_rounds_up_in_the_mail_as_the_file_displays_it(
    language: str,
    below: bool,
    figure: str,
    without: str,
    cells: list[str],
    totals: list[float],
) -> None:
    tomorrow, outage = (nextafter(value, 0) if below else value for value in (24.125, 30.125))
    source = context(payload(total=outage), payload(total=tomorrow), status="estimated")
    message = rendered(source, language)
    assert stored_cells(message, ("C7", "D7")) == cells
    assert f">{figure}&nbsp;<span" in message["html"]
    assert f"{figure} MWh" in message["body"]
    assert f"{without}\u00a0MWh" in message["html"]
    assert f"{without} MWh" in message["body"]
    book = load_workbook(BytesIO(b64decode(message["attachment_base64"])))
    summary = book.worksheets[0]
    actual_totals = [summary.cell(7, column).value for column in (3, 4)]
    assert actual_totals == totals
    formats = {summary.cell(7, column).number_format for column in (3, 4)}
    assert formats == {"#,##0.00"}


def test_each_report_names_its_workspace_and_omits_basis_and_assumption_lines() -> None:
    from typing import Any

    for language, limit in [
        ("en", "Grid export limit"),
        ("tr", "Şebekeye veriş s\u0131n\u0131r\u0131"),
    ]:
        for kind in ("complete", "incomplete", "stale", "stopped", "absent"):
            source = context(
                empty() if kind == "absent" else payload(missing=kind == "incomplete"),
                payload(total=0) if kind == "stopped" else None,
                today=empty() if kind == "absent" else payload(),
                status="estimated",
            )
            source.update(
                tenant_id=3,
                region_id=9,
                workspace_name="=Delta\u202e",
                plant_name="=Ova" + "Ş" * 40,
            )
            days = cast(list[dict[str, Any]], source["days"])
            for index, day in enumerate(days):
                day["assumed_state"] = (
                    None
                    if kind == "absent"
                    else dict(
                        stations_in_service=None,
                        station_count=None,
                        panels_mwp=100 if index else 48,
                        whole_plant=bool(index),
                        since=None,
                    )
                )
                day["forecast_basis"] = (
                    None
                    if kind == "absent"
                    else dict(
                        panel_capacity_mwp=100 if index else 90,
                        limit_mw=76 if index else 70,
                        limit_kind="export_limit",
                        measurement_basis="net_export",
                        history_from="2026-01-01",
                        history_through="2026-11-12",
                        meter_days=23,
                        simulated=False,
                        configuration_assumed=None,
                    )
                )
            result = rendered(source, language, stale=kind == "stale")
            assert result["subject"].endswith(" · =Delta")
            assert result["subject"].startswith("=Ova" + "Ş" * 23 + "…: ")
            for part in ("body", "html"):
                assert "=Delta" in result[part]
                assert "=Ova" + "Ş" * 40 in result[part]
                assert "(#" not in result[part]
                assert "\u202e" not in result[part]
            if kind == "absent":
                assert "attachment_name" not in result
                continue
            assert result["attachment_name"] == "ova" + "s" * 21 + "-2026-11-16.xlsx"
            for text in [result["body"], workbook_text(result)]:
                normalized = text.replace("\xa0", " ")
                assert "100 MWp" not in normalized
                assert "48 MWp" not in normalized
                assert f"{limit}:" not in normalized


@pytest.mark.parametrize(
    ("first", "through"),
    [(None, None), ("2026-11-15", None), ("2026-11-01", "2026-11-12")],
)
def test_basis_details_are_omitted_from_mail_and_workbook(
    first: str | None, through: str | None
) -> None:
    source = context(payload())
    for day in cast(list[dict[str, object]], source["days"]):
        day["forecast_basis"] = dict(
            panel_capacity_mwp=90,
            limit_mw=None,
            limit_kind=None,
            measurement_basis="ac_generation",
            history_from=first,
            history_through=through,
            meter_days=None,
            simulated=False,
            configuration_assumed=None,
        )
    message = rendered(source)
    for text in (message["body"], workbook_text(message)):
        assert "Meter point" not in text
        assert "Grid export limit" not in text
        assert "Inverter capacity" not in text
        assert "History" not in text
        assert "measured day" not in text


def test_present_report_defaults_legacy_frozen_context_to_60_minutes() -> None:
    legacy = context(payload())
    assert "resolution_minutes" not in legacy
    report = present_report(legacy, prepared_at=START, stale=False)
    assert report.resolution_minutes == 60
    assert report.days[0].resolution_minutes == 60
    assert report.days[1].resolution_minutes == 60

    missing_day = context(None)
    missing_day["resolution_minutes"] = 15
    missing_report = present_report(missing_day, prepared_at=START, stale=False)
    assert missing_report.resolution_minutes == 15
    assert missing_report.days[1].resolution_minutes == 15

    for invalid in (None, True, 30):
        normal = payload()
        normal["resolution_minutes"] = invalid
        source = context(normal)
        source["resolution_minutes"] = 15
        presented = present_report(source, prepared_at=START, stale=False)
        assert presented.days[1].resolution_minutes == 15


@pytest.mark.parametrize(
    ("language", "below_text", "exact_text", "power_note"),
    [
        ("en", "24.12", "24.13", "24.14\u00a0MWp"),
        ("tr", "24,12", "24,13", "24,14\u00a0MWp"),
    ],
)
def test_mail_and_workbook_match_browser_rounding_and_keep_power_notes(
    language: str, below_text: str, exact_text: str, power_note: str
) -> None:
    from pyracast.plants.display_units import display_units_for
    from pyracast.plants.models import LicenceKind

    below_value = nextafter(24.125, 0)
    below_source = context(payload(total=30.125), payload(total=below_value), status="estimated")
    below_source["open_losses"] = [
        {
            "effect": "reduced_capacity",
            "since": "2026-11-10",
            "question": "still_so",
            "panels_mwp": 24.134999999999998,
            "stations_out_count": None,
        }
    ]
    below_message = rendered(below_source, language)
    assert f">{below_text}&nbsp;<span" in below_message["html"]
    assert f"{below_text} MWh" in below_message["body"]
    assert power_note in below_message["html"]
    book = load_workbook(BytesIO(b64decode(below_message["attachment_base64"])))
    assert book.worksheets[0]["C7"].value == 24.12
    assert book.worksheets[0]["C7"].number_format == "#,##0.00"
    assert book.worksheets[0]["D7"].value == 30.13

    exact_source = context(payload(total=24.125))
    exact_message = rendered(exact_source, language)
    assert f">{exact_text}&nbsp;<span" in exact_message["html"]
    exact_book = load_workbook(BytesIO(b64decode(exact_message["attachment_base64"])))
    assert exact_book.worksheets[0]["C7"].value == 24.13

    small_units = display_units_for(0.005, LicenceKind.UNLICENSED)
    small_source = context(payload(total=0.0010049999999999998))
    small_source["display_units"] = small_units.as_dict()
    small_message = rendered(small_source, language)
    small_text = "1.00" if language == "en" else "1,00"
    assert f">{small_text}&nbsp;<span" in small_message["html"]
    assert f"{small_text} kWh" in small_message["body"]
    small_book = load_workbook(BytesIO(b64decode(small_message["attachment_base64"])))
    assert small_book.worksheets[0]["C7"].value == 1.0
    assert small_book.worksheets[0]["C7"].number_format == "#,##0.00"


def test_quarter_days_show_hourly_body_table_and_universal_gap_notes_in_both_languages() -> None:
    quarter_start = datetime(2026, 11, 16, 8, tzinfo=UTC)
    step = timedelta(minutes=15)
    quarter_payload: dict[str, object] = {
        "start": datetime(2026, 11, 15, 21, tzinfo=UTC).isoformat(),
        "end": datetime(2026, 11, 16, 21, tzinfo=UTC).isoformat(),
        "resolution_minutes": 15,
        "intervals": [
            {
                "start": (quarter_start + index * step).isoformat(),
                "end": (quarter_start + (index + 1) * step).isoformat(),
                "energy_mwh": 0.25 * (index + 1),
                "partial_energy_mwh": 0.25 * (index + 1),
                "coverage_fraction": 1.0,
                "complete": True,
            }
            for index in range(4)
        ],
        "daylight": {
            "energy_mwh": 2.5,
            "partial_energy_mwh": 2.5,
            "coverage_fraction": 1.0,
            "windows": [
                {
                    "start": quarter_start.isoformat(),
                    "end": (quarter_start + timedelta(hours=1)).isoformat(),
                }
            ],
        },
    }

    # 15-minute plant carries hourly rows in the body and omits the old attachment sentence.
    with_quarters = context(quarter_payload, today=payload(total=1.25))
    with_quarters["resolution_minutes"] = 15
    report_with_quarters = present_report(with_quarters, prepared_at=START, stale=False)
    assert [d.day for d in report_with_quarters.days if d.quarter_intervals] == [date(2026, 11, 16)]

    for language, expected_row in (
        ("en", "11:00  2.500"),
        ("tr", "11:00  2,500"),
    ):
        message = rendered(with_quarters, language)
        assert expected_row in message["body"]
        assert "attached Excel" not in message["body"]
        assert "ekteki Excel" not in message["body"]

    # 15-minute plant whose tomorrow is missing has no quarter days and no attachment sentence.
    fallback_only = context(None, today=payload(total=1.25))
    fallback_only["resolution_minutes"] = 15
    report_fallback = present_report(fallback_only, prepared_at=START, stale=False)
    assert [d.day for d in report_fallback.days if d.quarter_intervals] == []
    for language in ("en", "tr"):
        message = rendered(fallback_only, language)
        assert "attached Excel" not in message["body"]
        assert "ekteki Excel" not in message["body"]

    # Universal gap notes ("part of the day") apply to hourly and 15-minute plants in EN and TR.
    for interval_minutes in (60, 15):
        incomplete = context(payload(missing=True), today=payload(total=1.25))
        incomplete["resolution_minutes"] = interval_minutes
        for language, mail_note, sheet_note in (
            (
                "en",
                "Data is missing for part of the day, so no daily total is given.",
                "Mon 16 Nov 2026: data is missing for part of the day; no daily total.",
            ),
            (
                "tr",
                "Günün bir bölümünde veri eksik, bu yüzden günlük toplam verilmedi.",
                "16 Kas\u0131m 2026 Pazartesi: günün bir bölümünde veri eksik; günlük toplam yok.",
            ),
        ):
            message = rendered(incomplete, language)
            assert mail_note in message["body"]
            assert mail_note in message["html"]
            assert sheet_note in workbook_text(message)
            assert "some hours" not in message["body"]
            assert "baz\u0131 saatler" not in message["body"].lower()


def test_render_forecast_bodies_and_footer_helpers_preserve_rendering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.notifications.reminder_notice import reminder_footer
    from pyracast.notifications.rendering import render_forecast_bodies
    from pyracast.notifications.report_notes import NBSP, panels_text, since_day_text
    from pyracast.plants.display_units import display_units_for

    def fail_workbook(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("render_forecast_bodies must not build a workbook")

    monkeypatch.setattr("pyracast.notifications.rendering.build_workbook", fail_workbook)

    with translation.override("en"):
        assert panels_text(122.0, display_units_for(130.48, None)) == f"122{NBSP}MWp"
        assert panels_text(0.4505, display_units_for(0.5, "unlicensed")) == f"450.5{NBSP}kWp"
        assert since_day_text(date(2026, 12, 7)) == f"7{NBSP}Dec{NBSP}2026"
        footer = reminder_footer()
        assert (
            footer
            == "The workspace administrators choose the send time, the updates and the recipients."
        )
        mail = ForecastMail(footer=footer, plant_url=PLANT_URL)
        for source in (context(payload()), context(None, today=None)):
            bodies = render_forecast_bodies(
                prepared_at=START,
                report_context=source,
                stale=False,
                mail=mail,
            )
            assert bodies.keys() == {"subject", "body", "html"}
            assert f"<title>{bodies['subject']}</title>" in bodies["html"]
    with translation.override("tr"):
        assert since_day_text(date(2026, 12, 7)) == f"7{NBSP}Aral\u0131k{NBSP}2026"
        assert (
            reminder_footer() == "Gönderim saatini, güncellemeleri ve al\u0131c\u0131lar\u0131 "
            "çal\u0131şma alan\u0131 yöneticileri belirler."
        )


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("partial_middle", [False, True])
def test_incomplete_hour_between_positive_hours_shows_dash_in_text_and_html(
    language: str,
    partial_middle: bool,
) -> None:
    middle = interval(1, None, 0.5 if partial_middle else 0)
    if partial_middle:
        middle["partial_energy_mwh"] = 0.75
    tomorrow: dict[str, object] = {
        "intervals": [interval(0, 2.5), middle, interval(2, 1.5)],
        "daylight": {
            "energy_mwh": None,
            "partial_energy_mwh": 4.75 if partial_middle else 4.0,
            "energy_kwh_m2": None,
            "partial_energy_kwh_m2": 4.0,
            "coverage_fraction": 2 / 3,
            "windows": [
                {"start": START.isoformat(), "end": (START + timedelta(hours=3)).isoformat()}
            ],
        },
    }
    message = rendered(context(tomorrow), language)
    first_val = "2,500" if language == "tr" else "2.500"
    last_val = "1,500" if language == "tr" else "1.500"
    assert f"11:00  {first_val}\n12:00  —\n13:00  {last_val}" in message["body"]
    assert re.search(r">12:00</td>\s*<td[^>]*>—</td>", message["html"]) is not None
    assert "0.75" not in message["body"]
    assert "0,75" not in message["body"]
    assert "0.75" not in message["html"]
    assert "0,75" not in message["html"]


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("slot", [None, "2026-11-15T05:00:00Z"])
def test_stale_tomorrow_never_uses_todays_slot(language: str, slot: str | None) -> None:
    source = context(payload())
    cast(list[dict[str, object]], source["days"])[1]["slot_at"] = slot
    message = rendered(source, language, stale=True)
    title = (
        "Showing the previous forecast for tomorrow."
        if language == "en"
        else "Yar\u0131n için önceki tahmin gösteriliyor."
    )
    label = "Last update:" if language == "en" else "Son güncelleme:"
    for part in (message["body"], message["html"], workbook_text(message)):
        assert title in part
        assert (label in part) == (slot is not None)
        if slot:
            assert "08:00" in part
        assert "11:00" not in part.split(title, 1)[1][:40]
