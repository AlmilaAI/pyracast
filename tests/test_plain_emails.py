from __future__ import annotations

import re
from base64 import b64decode
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from html import unescape
from io import BytesIO
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.invitations import compose_invitation, invite_workspace_member
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    Tenant,
    UserLanguagePreference,
    WorkspaceRole,
)
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import OutageEffect
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.notifications.event_messages import compose_event_mail
from pyracast.notifications.formats import energy_number
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.reminder_notice import due_line, reminder_footer
from pyracast.notifications.rendering import (
    ForecastMail,
    not_ready_text,
    render_forecast,
    render_no_forecast,
)
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.display_units import display_units_for, plant_display_units
from pyracast.plants.incident_forecasts import KnownOutages
from pyracast.plants.models import (
    IssueVersionReason,
    MeasurementBasis,
    MethodIssueVersion,
    Plant,
    PlantSubmission,
)
from pyracast.plants.operations import set_plant_forecast_interval
from pyracast.plants.report_identity import MailIdentity
from tests.support.approvals import approve_region
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.invariants import stored_again
from tests.support.method_email import MORNING, TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.notifications import SLOT, attached_sheet, member_set

TZ = "Europe/Istanbul"
ZONE = ZoneInfo(TZ)
ORIGIN = "https://pyracast.example"
FOOTERS = {
    "en": "The workspace administrators choose the send time, the updates and the recipients.",
    "tr": "Gönderim saatini, güncellemeleri ve al\u0131c\u0131lar\u0131 "
    "çal\u0131şma alan\u0131 yöneticileri belirler.",
}


def _hourly_payload(day: date, values: list[float]) -> dict[str, object]:
    start = datetime(day.year, day.month, day.day, 5, 0, tzinfo=UTC)
    intervals = [
        {
            "start": (start + timedelta(hours=i)).isoformat(),
            "end": (start + timedelta(hours=i + 1)).isoformat(),
            "energy_mwh": value,
            "partial_energy_mwh": value,
            "coverage_fraction": 1.0,
            "complete": True,
        }
        for i, value in enumerate(values)
    ]
    total = sum(values)
    return {
        "intervals": intervals,
        "daylight": {
            "energy_mwh": total,
            "partial_energy_mwh": total,
            "coverage_fraction": 1.0,
            "windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(hours=len(values))).isoformat(),
                }
            ],
        },
    }


def _forecast_context(
    *,
    show_plant_id: bool = False,
    whole_plant: bool = True,
    open_losses: list[dict[str, object]] | None = None,
    outage: dict[str, object] | None = None,
) -> dict[str, object]:
    today = date(2026, 12, 21)
    tomorrow = date(2026, 12, 22)
    slot = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    assumed = {
        "stations_in_service": 12 if whole_plant else 10,
        "station_count": 12,
        "panels_mwp": 100.0 if whole_plant else 80.0,
        "since": "2026-12-18",
        "whole_plant": whole_plant,
    }
    basis = {
        "panel_capacity_mwp": 100.0,
        "limit_mw": 90.0,
        "limit_kind": "export_limit",
        "measurement_basis": MeasurementBasis.NET_EXPORT.value,
        "history_from": "2026-01-01",
        "history_through": "2026-12-20",
        "meter_days": 340,
        "simulated": False,
        "configuration_assumed": False,
    }
    return {
        "plant_id": 3,
        "tenant_id": 3,
        "region_id": 3,
        "workspace_name": "Hayat Kimya",
        "show_plant_id": show_plant_id,
        "plant_name": "Bor GES",
        "timezone": TZ,
        "display_units": display_units_for(100.0, "licensed").as_dict(),
        "open_losses": open_losses or [],
        "days": [
            {
                "date": today.isoformat(),
                "slot_at": slot.isoformat(),
                "assumed_state": assumed,
                "forecast_basis": basis,
                "normal": _hourly_payload(today, [0.0, 42.15, 78.4, 0.0]),
                "outage": None,
                "outage_status": None,
            },
            {
                "date": tomorrow.isoformat(),
                "slot_at": slot.isoformat(),
                "assumed_state": assumed,
                "forecast_basis": basis,
                "normal": _hourly_payload(tomorrow, [0.0, 51.2345, 84.5674, 0.0]),
                "outage": outage,
                "outage_status": "estimated" if outage is not None else None,
                "other": {
                    "assumption": "no_outage",
                    "result": _hourly_payload(tomorrow, [0.0, 51.2345, 84.5674, 0.0]),
                }
                if outage is not None
                else None,
            },
        ],
    }


def _parse_text_hours(body: str) -> list[tuple[str, str]]:
    """The first figure of each hour, the forecast."""
    rows: list[tuple[str, str]] = []
    for line in body.splitlines():
        match = re.fullmatch(r"(\d{2}:\d{2})\s+([\d.,]+)(?:\s+[\d.,]+)?", line.strip())
        if match:
            rows.append((match.group(1), match.group(2)))
    return rows


def _parse_html_hours(html: str) -> list[tuple[str, str]]:
    return re.findall(
        r"<td[^>]*>(\d{2}:\d{2})</td>\s*<td[^>]*>([\d.,]+)</td>",
        unescape(html),
    )


def _workbook_tomorrow_hours(message: EmailMultiAlternatives, target_day: date) -> dict[str, float]:
    sheet = attached_sheet(message)
    rows = list(sheet.iter_rows(values_only=True))
    hourly_idx = next(
        i for i, row in enumerate(rows) if row[0] in ("Hourly values", "Saatlik değerler")
    )
    end_idx = next(
        (
            i
            for i in range(hourly_idx + 1, len(rows))
            if rows[i][0] in ("15-minute values", "15 dakikal\u0131k değerler")
        ),
        len(rows),
    )
    in_day = False
    found: dict[str, float] = {}
    for row in rows[hourly_idx + 1 : end_idx]:
        first, second, third = row[0], row[1], row[2]
        if isinstance(first, datetime) and second is None and first.date() == target_day:
            in_day = True
            continue
        if isinstance(first, datetime) and second is None and first.date() != target_day:
            if in_day:
                break
            continue
        if (
            in_day
            and isinstance(first, datetime)
            and isinstance(second, datetime)
            and isinstance(third, int | float)
        ):
            found[first.strftime("%H:%M")] = float(third)
    return found


@pytest.mark.parametrize("language", ["en", "tr"])
def test_forecast_email_presentation_is_plain_and_carries_tomorrow_hours_and_preheader(
    language: str,
) -> None:
    ctx = _forecast_context(whole_plant=True)
    with translation.override(language):
        rendered = render_forecast(
            prepared_at=datetime(2026, 12, 21, 5, 0, tzinfo=UTC),
            report_context=ctx,
            stale=False,
            mail=ForecastMail(
                footer=FOOTERS[language],
                plant_url=f"{ORIGIN}/app/w/3/plants/3/forecast/",
                outages_url=f"{ORIGIN}/app/w/3/plants/3/outages/",
            ),
        )

    body = rendered["body"]
    html = unescape(rendered["html"])
    expected_hours = [
        ("09:00", "51.235" if language == "en" else "51,235"),
        ("10:00", "84.567" if language == "en" else "84,567"),
    ]
    assert _parse_text_hours(body) == expected_hours
    assert _parse_html_hours(html) == expected_hours
    # Zero-production twilight hours (08:00, 11:00) are omitted from the body table.
    assert "08:00" not in body
    assert "11:00" not in body

    # Preheader carries tomorrow's total before the visible article.
    preheader = "Tomorrow: 135.80 MWh" if language == "en" else "Yar\u0131n: 135,80 MWh"
    assert f">{preheader}</div>" in html
    assert html.index(preheader) < html.index('role="article"')

    # Removed clutter: attachment line, basis, whole-plant assumption, fresh data time.
    for forbidden in (
        "attached Excel",
        "ekteki Excel",
        "Meter point",
        "Ölçüm noktas\u0131",
        "History used",
        "Kullan\u0131lan geçmiş",
        "Assumes:",
        "Varsay\u0131m:",
        "Forecast data:",
        "Tahmin verisi:",
    ):
        assert forbidden not in body
        assert forbidden not in html

    # Clean attachment filename without system IDs when plant name is unique.
    assert rendered["attachment_name"] == "bor-ges-2026-12-22.xlsx"

    # Workbook header, tomorrow-first order, no Unit/Forecast data/basis/whole-plant rows.
    book = load_workbook(BytesIO(b64decode(rendered["attachment_base64"])))
    sheet = book.worksheets[0]
    values = [list(row) for row in sheet.iter_rows(values_only=True)]
    assert values[0][0] == "Bor GES · Hayat Kimya"
    assert values[1][0] == ("Generation forecast" if language == "en" else "Üretim tahmini")
    assert values[2][0] == ("Türkiye time" if language == "en" else "Türkiye saatiyle")
    flat_text = " ".join(str(cell) for row in values for cell in row if cell is not None)
    for forbidden in (
        "(#3)",
        "Europe/Istanbul",
        "Unit:",
        "Birim:",
        "Forecast data",
        "Tahmin verisi",
        "Assumes:",
        "Varsay\u0131m:",
        "Meter point",
        "Ölçüm noktas\u0131",
        "Pyracast",
    ):
        assert forbidden not in flat_text
    # Daily totals list tomorrow before today.
    daily_idx = next(
        i for i, row in enumerate(values) if row[0] in ("Daily totals", "Günlük toplamlar")
    )
    tomorrow_cell = values[daily_idx + 2][0]
    today_cell = values[daily_idx + 3][0]
    assert isinstance(tomorrow_cell, datetime)
    assert tomorrow_cell.date() == date(2026, 12, 22)
    assert isinstance(today_cell, datetime)
    assert today_cell.date() == date(2026, 12, 21)
    # Hourly section lists tomorrow before today.
    hourly_idx = next(
        i for i, row in enumerate(values) if row[0] in ("Hourly values", "Saatlik değerler")
    )
    day_headers = [
        row[0].date()
        for row in values[hourly_idx + 1 :]
        if isinstance(row[0], datetime) and row[1] is None
    ]
    assert day_headers == [date(2026, 12, 22), date(2026, 12, 21)]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_stale_notice_partial_loss_question_no_forecast_and_duplicate_filename(
    language: str,
) -> None:
    ctx = _forecast_context(
        show_plant_id=True,
        whole_plant=False,
        open_losses=[
            {
                "effect": "stations_out",
                "since": "2026-12-18",
                "question": "still_so",
                "panels_mwp": None,
                "stations_out_count": 2,
            }
        ],
    )
    with translation.override(language):
        rendered = render_forecast(
            prepared_at=datetime(2026, 12, 21, 5, 0, tzinfo=UTC),
            report_context=ctx,
            stale=True,
            mail=ForecastMail(
                footer="Footer",
                plant_url=f"{ORIGIN}/app/w/3/plants/3/forecast/",
                outages_url=f"{ORIGIN}/app/w/3/plants/3/outages/",
                edition="08:00",
            ),
        )
        no_data = render_no_forecast(
            MailIdentity(3, "Hayat Kimya", 3, "Bor GES", show_plant_id=False),
            date(2026, 12, 22),
            ForecastMail(footer="Footer", plant_url=f"{ORIGIN}/app/w/3/plants/3/forecast/"),
            not_ready=not_ready_text(datetime(2026, 12, 21, 12, 25, tzinfo=UTC), TZ),
            units=display_units_for(100.0, "licensed"),
        )

    body = rendered["body"]
    html = unescape(rendered["html"]).replace("\xa0", " ")
    expected_question = (
        "2 inverter stations out since 18 Dec 2026. Still out?"
        if language == "en"
        else (
            "18 Aral\u0131k 2026 tarihinden beri 2 inverter istasyonu "
            "devre d\u0131ş\u0131. Hâlâ devre d\u0131ş\u0131 m\u0131?"
        )
    )
    expected_link_label = "Update outages" if language == "en" else "Kesintileri güncelle"
    today_word = "Today" if language == "en" else "Bugün"
    assert expected_question in body
    assert expected_question in html
    assert expected_link_label in body
    assert expected_link_label in html
    # Placed right under tomorrow's figure, before Today.
    assert body.index(expected_question) < body.index(today_word)
    assert html.index(expected_question) < html.index(today_word)
    assert "Assumes:" not in body
    assert "Varsay\u0131m:" not in body

    expected_stale = (
        "The forecast could not be updated. Last update: 21 Dec 2026, 08:00"
        if language == "en"
        else "Tahmin güncellenemedi. Son güncelleme: 21 Aral\u0131k 2026, 08:00"
    )
    preview, visible = html.split('class="mail-preheader"', 1)[1].split("</div>", 1)
    tomorrow, today = ("135.80", "120.55") if language == "en" else ("135,80", "120,55")
    assert preview.index(expected_stale) < preview.index(tomorrow)
    for part in (body, visible.replace("</strong>", "")):
        assert part.count(expected_stale) == 1
        assert part.index(expected_stale) < part.index(tomorrow) < part.index(today)
    assert expected_stale in body
    assert expected_stale.replace(". ", ".</strong> ") in html or expected_stale in html

    # Stale report without slot_at omits "Last update:" cleanly in body, HTML, and workbook.
    no_slot_ctx = deepcopy(ctx)
    for day_row in cast(list[dict[str, object]], no_slot_ctx["days"]):
        day_row["slot_at"] = None
    with translation.override(language):
        no_slot_rendered = render_forecast(
            prepared_at=datetime(2026, 12, 21, 5, 0, tzinfo=UTC),
            report_context=no_slot_ctx,
            stale=True,
            mail=ForecastMail(
                footer="Footer",
                plant_url=f"{ORIGIN}/app/w/3/plants/3/forecast/",
                outages_url=f"{ORIGIN}/app/w/3/plants/3/outages/",
            ),
        )
    expected_headline = (
        "The forecast could not be updated." if language == "en" else "Tahmin güncellenemedi."
    )
    assert expected_headline in no_slot_rendered["body"]
    assert "Last update:" not in no_slot_rendered["body"]
    assert "Son güncelleme:" not in no_slot_rendered["body"]
    no_slot_book = load_workbook(BytesIO(b64decode(no_slot_rendered["attachment_base64"])))
    no_slot_cells = [cell.value for cell in no_slot_book.worksheets[0]["A"]]
    assert expected_headline in no_slot_cells

    # Duplicate-named plant keeps region id in filename and workbook heading.
    assert rendered["attachment_name"] == "bor-ges-3-2026-12-22-0800.xlsx"
    book = load_workbook(BytesIO(b64decode(rendered["attachment_base64"])))
    assert book.worksheets[0]["A1"].value == "Bor GES (#3) · Hayat Kimya"

    # Shortened no-forecast sentence and preheader.
    expected_no_data = (
        "Tomorrow's forecast is not ready yet. If it becomes ready, we will email you again by "
        "15:25."
        if language == "en"
        else "Yar\u0131n\u0131n tahmini henüz haz\u0131r değil. "
        "Haz\u0131r olursa en geç 15:25'te yeniden e-posta göndeririz."
    )
    assert expected_no_data in no_data["body"]
    assert "no figures" not in no_data["body"]
    assert "rakam yoktur" not in no_data["body"]
    no_data_preheader = (
        "Tomorrow&#x27;s forecast is not ready yet."
        if language == "en"
        else "Yar\u0131n\u0131n tahmini henüz haz\u0131r değil."
    )
    assert f">{no_data_preheader}</div>" in no_data["html"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "case",
    ["normal", "quarter_plant", "versioned", "bounded_stop_overlay", "full_stop_overlay"],
)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_body_workbook_and_forecast_page_agree_hour_by_hour(
    method_email: tuple[System, Plant, NotificationDelivery, Any],
    stable_workbook: None,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    language: str,
) -> None:
    system, plant, delivery, facts = method_email
    delivery.language = language
    delivery.save(update_fields=("language",))
    today_issue = issue(facts, TODAY, MORNING - timedelta(days=1), 55)
    tomorrow_issue = issue(facts, TOMORROW, MORNING, 70)

    if case == "quarter_plant":
        assert tomorrow_issue.payloads is not None
        hourly = deepcopy(tomorrow_issue.payloads["60"])
        start, end = local_day_bounds(TOMORROW, TZ)
        daylight_start = start + timedelta(hours=9)
        daylight_end = daylight_start + timedelta(hours=2)
        step = timedelta(minutes=15)
        quarters = []
        cursor = start
        while cursor < end:
            stop = cursor + step
            energy = (70.0 * 0.25) if daylight_start <= cursor < daylight_end else 0.0
            quarters.append(
                {
                    "start": cursor.isoformat(),
                    "end": stop.isoformat(),
                    "mean_power_mw": energy * 4.0,
                    "energy_mwh": energy,
                    "partial_energy_mwh": energy,
                    "coverage_fraction": 1.0,
                    "complete": True,
                }
            )
            cursor = stop
        q_payload = deepcopy(hourly)
        q_payload["start"] = start.isoformat()
        q_payload["end"] = end.isoformat()
        q_payload["resolution_minutes"] = 15
        q_payload["intervals"] = quarters
        stored_again(tomorrow_issue, payloads={"15": q_payload, "60": hourly})
        set_plant_forecast_interval(
            Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 15
        )
    elif case == "versioned":
        assert tomorrow_issue.payloads is not None
        ver_payloads = deepcopy(tomorrow_issue.payloads)
        for row in ver_payloads["60"]["intervals"]:
            if row["energy_mwh"]:
                row["energy_mwh"] = round(float(row["energy_mwh"]) * 0.8, 4)
                row["partial_energy_mwh"] = row["energy_mwh"]
        new_total = sum(float(row["energy_mwh"] or 0.0) for row in ver_payloads["60"]["intervals"])
        ver_payloads["60"]["daylight"]["energy_mwh"] = new_total
        ver_payloads["60"]["daylight"]["partial_energy_mwh"] = new_total
        MethodIssueVersion.objects.create(
            issue=tomorrow_issue,
            plant_id=tomorrow_issue.plant_id,
            capacity=tomorrow_issue.capacity,
            version_number=1,
            call_fingerprint="1" * 64,
            day_fingerprint="a" * 64,
            incident_revision_ids=[],
            reason=IssueVersionReason.OUTAGE_RECORD,
            calculated_at=SLOT - timedelta(minutes=2),
            committed_at=SLOT - timedelta(minutes=1),
            inputs=deepcopy(tomorrow_issue.inputs),
            diagnostics=deepcopy(tomorrow_issue.diagnostics),
            payloads=ver_payloads,
            steps=deepcopy(tomorrow_issue.steps),
            stages=deepcopy(tomorrow_issue.stages),
        )
    elif case == "bounded_stop_overlay":
        # A plan takes whole hours only, so record a real past full stop for the PostgreSQL
        # figure-identity trigger and supply a bounded tomorrow stop (09:30-10:00) at the shared
        # known_outages seam so Forecast API, mail body, and workbook run real incident_scenario
        # with 09:00 reduced (35.000) and 10:00 unaffected (70.000).
        today_start, _ = local_day_bounds(TODAY, TZ)
        tomorrow_start, _ = local_day_bounds(TOMORROW, TZ)
        monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=10))
        recorded = save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind="inverter",
            title="Morning breaker maintenance",
            notes="",
            starts_at=today_start + timedelta(hours=8),
            ends_at=today_start + timedelta(hours=8, minutes=15),
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
        revision = recorded.revisions.get()
        Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)
        bounded = IncidentEvidence(
            incident_id=recorded.pk,
            revision_id=revision.pk,
            revision=revision.revision,
            recorded_at=revision.created_at,
            kind=recorded.kind,
            title=recorded.title,
            notes=recorded.notes,
            starts_at=tomorrow_start + timedelta(hours=9, minutes=30),
            ends_at=tomorrow_start + timedelta(hours=10),
            effect=OutageEffect.PLANT_STOPPED,
            stations_out=(),
            available_dc_mw=None,
            declared_configuration_id=recorded.declared_configuration_id,
            cancelled_at=None,
        )

        def bounded_outages(
            plant_id: int, start: datetime, end: datetime, _known_at: datetime
        ) -> KnownOutages:
            assert plant_id == plant.pk
            return KnownOutages((bounded,) if bounded.overlaps(start, end) else (), ())

        monkeypatch.setattr("pyracast.notifications.report_data.known_outages", bounded_outages)
        monkeypatch.setattr("pyracast.plants.day_overlays.known_outages", bounded_outages)
    elif case == "full_stop_overlay":
        monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=10))
        save_incident(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            kind="inverter",
            title="Ongoing full stop",
            notes="",
            starts_at=SLOT - timedelta(hours=1),
            ends_at=None,
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
        Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=None)

    assert today_issue.pk is not None
    assert process_notification(delivery.pk, SLOT)
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    ((html_body, _),) = message.alternatives
    assert isinstance(html_body, str)

    # Read Forecast API at SLOT for TOMORROW.
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    client = Client()
    client.force_login(system.member)
    response = client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/forecast/?date={TOMORROW.isoformat()}"
    )
    assert response.status_code == 200
    page_data = response.json()
    units = plant_display_units(plant, today=TODAY)

    # Compute expected hourly positive figures from the Forecast API payload.
    source_result = (
        page_data["outage_scenario"]["result"]
        if page_data.get("outage_scenario")
        and page_data["outage_scenario"].get("status") in ("estimated", "planned")
        and page_data["outage_scenario"].get("result") is not None
        else page_data["result"]
    )
    page_by_hour: dict[str, float] = {}
    for row in source_result["intervals"]:
        local_start = datetime.fromisoformat(row["start"]).astimezone(ZONE)
        hour_key = local_start.replace(minute=0, second=0, microsecond=0).strftime("%H:%M")
        energy = row.get("energy_mwh")
        if energy is not None:
            page_by_hour[hour_key] = page_by_hour.get(hour_key, 0.0) + float(energy)

    with translation.override(language):
        expected_rows = [
            (hour, energy_number(val, scale=units.scale, decimals=units.hourly_decimals))
            for hour, val in sorted(page_by_hour.items())
            if (units.round_hourly(val) or 0) > 0
        ]
    positive_rows = expected_rows
    if case == "full_stop_overlay":
        assert positive_rows == []
        assert page_by_hour["09:00"] == page_by_hour["10:00"] == 0
        assert _workbook_tomorrow_hours(message, TOMORROW) == {"09:00": 0, "10:00": 0}
        stopped = "0.000" if language == "en" else "0,000"
        expected_rows = [("09:00", stopped), ("10:00", stopped)]
        zero = "0.00" if language == "en" else "0,00"
        without = "140.00" if language == "en" else "140,00"
        assert f"{zero} MWh" in str(message.body)
        assert without in str(message.body)
    elif case == "bounded_stop_overlay":
        # Independent assertions on the reduced (09:00 -> 35.000) and unaffected (10:00 -> 70.000)
        # hours across Forecast API, both mail alternatives, and workbook columns.
        assert page_by_hour["09:00"] == pytest.approx(35.0)
        assert page_by_hour["10:00"] == pytest.approx(70.0)
        expected_bounded = (
            [("09:00", "35.000"), ("10:00", "70.000")]
            if language == "en"
            else [("09:00", "35,000"), ("10:00", "70,000")]
        )
        assert expected_rows == expected_bounded
        total_with_stop = "105.00 MWh" if language == "en" else "105,00 MWh"
        note_without_stop = (
            "Includes the planned full outage.\nWithout an outage: 140.00 MWh"
            if language == "en"
            else "Planl\u0131 tam kesinti dahil.\nKesintisiz: 140,00 MWh"
        )
        body_text = str(message.body)
        assert total_with_stop in body_text
        assert note_without_stop in body_text
        assert body_text.index(total_with_stop) < body_text.index(note_without_stop)
        sheet = attached_sheet(message)
        assert (sheet["C7"].value, sheet["D7"].value) == (105.0, 140.0)
        assert (sheet["C7"].number_format, sheet["D7"].number_format) == ("#,##0.00", "#,##0.00")
    else:
        assert expected_rows

    # Mail plain text and HTML match Forecast page hour by hour.
    assert _parse_text_hours(str(message.body)) == expected_rows
    assert _parse_html_hours(html_body) == expected_rows

    # Attached workbook matches Forecast page hour by hour on every positive hour.
    wb_hours = _workbook_tomorrow_hours(message, TOMORROW)
    with translation.override(language):
        wb_positive = [
            (hour, energy_number(val, scale=1, decimals=units.hourly_decimals))
            for hour, val in sorted(wb_hours.items())
            if val > 0
        ]
    assert wb_positive == positive_rows


@pytest.mark.parametrize("language", ["en", "tr"])
def test_kept_stop_figures_stale_notice_late_line_and_hourly_precision(language: str) -> None:
    ctx = _forecast_context(
        whole_plant=True,
        outage=_hourly_payload(date(2026, 12, 22), [0.0, 25.61725, 84.5674, 0.0]),
    )
    with translation.override(language):
        rendered = render_forecast(
            prepared_at=datetime(2026, 12, 21, 5, 30, tzinfo=UTC),
            report_context=ctx,
            stale=True,
            mail=ForecastMail(
                footer=FOOTERS[language],
                plant_url=f"{ORIGIN}/app/w/3/plants/3/forecast/",
                outages_url=f"{ORIGIN}/app/w/3/plants/3/outages/",
                due_line="Sent late (due at 08:00)."
                if language == "en"
                else "Geç gönderildi (planlanan saat 08:00).",
            ),
        )
    body = rendered["body"]
    html = unescape(rendered["html"]).replace("\xa0", " ")

    # Day totals keep 2 decimals (summary_decimals); stop-included figure comes first.
    with_stop = "110.18 MWh" if language == "en" else "110,18 MWh"
    without_stop_note = (
        "Without an outage: 135.80 MWh" if language == "en" else "Kesintisiz: 135,80 MWh"
    )
    today_total = "120.55 MWh" if language == "en" else "120,55 MWh"
    # Hourly rows use hourly_decimals (3 decimals for licensed >= 10 MWp) with in-force stop values.
    expected_hours = (
        [("09:00", "25.617"), ("10:00", "84.567")]
        if language == "en"
        else [("09:00", "25,617"), ("10:00", "84,567")]
    )
    stale_text = (
        "The forecast could not be updated. Last update: 21 Dec 2026, 08:00"
        if language == "en"
        else "Tahmin güncellenemedi. Son güncelleme: 21 Aral\u0131k 2026, 08:00"
    )
    late_text = (
        "Sent late (due at 08:00)."
        if language == "en"
        else "Geç gönderildi (planlanan saat 08:00)."
    )
    assert with_stop in body
    assert without_stop_note in body
    assert body.index(with_stop) < body.index(without_stop_note)
    assert today_total in body
    assert _parse_text_hours(body) == expected_hours
    assert _parse_html_hours(html) == expected_hours
    assert stale_text in body
    assert stale_text.replace(". ", ".</strong> ") in html
    assert late_text in body
    assert late_text in html

    book = load_workbook(BytesIO(b64decode(rendered["attachment_base64"])))
    sheet = book.worksheets[0]
    assert sheet["A6"].value == stale_text
    assert (sheet["C8"].value, sheet["D8"].value) == (110.18, 135.8)
    assert (sheet["C9"].value, sheet["D9"].value) == (120.55, None)
    assert (sheet["C8"].number_format, sheet["D8"].number_format) == ("#,##0.00", "#,##0.00")
    rows = list(sheet.iter_rows(values_only=True))
    hourly_idx = next(
        i for i, row in enumerate(rows) if row[0] in ("Hourly values", "Saatlik değerler")
    )
    # Tomorrow's block opens with its day and column titles, then starts where the forecast does.
    nine = hourly_idx + 5
    assert sheet.cell(nine, 3).value == 25.617
    assert sheet.cell(nine, 4).value == 51.235
    assert sheet.cell(nine, 3).number_format == "#,##0.000"
    assert sheet.cell(nine + 1, 3).value == 84.567
    assert sheet.cell(nine + 1, 4).value == 84.567
    assert sheet.cell(nine + 1, 3).number_format == "#,##0.000"
    assert sheet.cell(nine + 2, 3).value is None


@pytest.mark.django_db(transaction=True)
@override_settings(PYRACAST_PUBLIC_ORIGIN=ORIGIN)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_workspace_event_mails_drop_redundant_text_and_guide_approval_when_email_is_off(
    language: str,
) -> None:
    system = make_system()
    system.member.email = "admin@example.com"
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(
        user=system.member, email="admin@example.com", verified=True, primary=True
    )
    UserLanguagePreference.objects.create(user=system.member, language=language)
    plant = Plant.objects.create(region=system.region, name="Bor GES")
    PlantSubmission.objects.create(
        production_start=plant_today(), plant=plant, submitted_by=system.member
    )

    # 1. Approval while forecast email is off: no redundant sentence, no Plant row, no Approved at,
    # no footer, and links straight to forecast email setup.
    approve_region(
        system.admin,
        system.region.pk,
        timezone.now(),
        verified_market_code=False,
    )
    approved_intent = OutboundMail.objects.latest("pk")
    approved_mail = compose_event_mail(approved_intent)
    assert isinstance(approved_mail, EmailMultiAlternatives)
    approved_html = unescape(str(approved_mail.alternatives[0][0]))
    for text in (approved_mail.body, approved_html):
        assert "Pyracast approved" not in text
        assert "Pyracast santrali onaylad\u0131" not in text
        assert "Plant:" not in text
        assert "Santral:" not in text
        assert "Approved at" not in text
        assert "Onay zaman\u0131" not in text
        assert "people with a role in it" not in text
        assert "rolü olan kişilere" not in text
    expected_next = (
        "Choose who receives the forecast email."
        if language == "en"
        else "Tahmin e-postas\u0131n\u0131n al\u0131c\u0131lar\u0131n\u0131 belirleyin."
    )
    expected_action = (
        "Set up the forecast email" if language == "en" else "Tahmin e-postas\u0131n\u0131 ayarla"
    )
    expected_url = (
        f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/settings/?view=reminders"
    )
    assert expected_next in approved_mail.body
    assert expected_action in approved_mail.body
    assert expected_url in approved_mail.body
    assert expected_url in approved_html

    # 2. If forecast email is already enabled, approval opens the plant without setup prompt.
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language=language,
        enabled=True,
        recipients=["reader@example.com"],
        now=NOW,
    )
    approved_with_email = compose_event_mail(approved_intent)
    assert isinstance(approved_with_email, EmailMultiAlternatives)
    assert expected_next not in approved_with_email.body
    assert expected_action not in approved_with_email.body
    assert (
        f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/forecast/"
        in approved_with_email.body
    )

    # 3. Suspension keeps only the effect sentence, no Plant/Suspended at/footer.
    decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Check location")
    suspended_intent = OutboundMail.objects.latest("pk")
    suspended_mail = compose_event_mail(suspended_intent)
    assert isinstance(suspended_mail, EmailMultiAlternatives)
    expected_suspended = (
        "Forecasts and forecast emails for the plant are stopped."
        if language == "en"
        else "Santralin tahminleri ve tahmin e-postalar\u0131 durduruldu."
    )
    assert expected_suspended in suspended_mail.body
    assert "Pyracast suspended" not in suspended_mail.body
    assert "Pyracast santrali ask\u0131ya ald\u0131" not in suspended_mail.body
    assert "Suspended at" not in suspended_mail.body
    assert "Ask\u0131ya alma zaman\u0131" not in suspended_mail.body
    assert "Plant:" not in suspended_mail.body
    assert "Santral:" not in suspended_mail.body


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_invitation_mail_names_workspace_and_inviter_and_hides_member_role(
    language: str,
) -> None:
    tenant = Tenant.objects.create(name="Hayat Kimya")
    inviter = User.objects.create_user(
        username="inviter",
        email="ali@hayat.example",
        first_name="Ali",
        last_name="Y\u0131lmaz",
    )
    Membership.objects.create(tenant=tenant, user=inviter, role=WorkspaceRole.ADMIN)
    member_invite = invite_workspace_member(
        Member(inviter), tenant.pk, "ayse@hayat.example", language=language
    )
    with transaction.atomic():
        member_mail = compose_invitation(member_invite.pk, language, NOW)
    assert isinstance(member_mail, EmailMultiAlternatives)
    member_html = unescape(str(member_mail.alternatives[0][0]))

    expected_subject = (
        "You are invited to Hayat Kimya"
        if language == "en"
        else "Hayat Kimya çal\u0131şma alan\u0131na davet edildiniz"
    )
    assert member_mail.subject == expected_subject
    expected_line = (
        "Ali Y\u0131lmaz invited you to Hayat Kimya."
        if language == "en"
        else "Ali Y\u0131lmaz sizi Hayat Kimya çal\u0131şma alan\u0131na davet etti."
    )
    expected_instruction = (
        "To accept, sign in or create an account with ayse@hayat.example."
        if language == "en"
        else (
            "Daveti kabul etmek için ayse@hayat.example adresiyle "
            "giriş yap\u0131n veya hesap aç\u0131n."
        )
    )
    expected_button = "Accept invitation" if language == "en" else "Daveti kabul et"
    expected_valid = "Valid until:" if language == "en" else "Son geçerlilik:"
    for content in (member_mail.body, member_html):
        assert expected_line in content
        assert expected_instruction in content
        assert expected_button in content
        assert expected_valid in content
        assert "(UTC+3)" not in content
        assert "Role:" not in content
        assert "Rol:" not in content
        assert "Invited role" not in content
        assert "Davet edildiğiniz rol" not in content

    # Admin invitation (from platform console) shows the administrator role and Pyracast support.
    admin_tenant = Tenant.objects.create(name="Güneş Enerji")
    platform_admin = User.objects.create_user(
        username="ops", email="ops@pyracast.example", is_staff=True, is_superuser=True
    )
    admin_invite = invite_workspace_member(
        Platform(platform_admin),
        admin_tenant.pk,
        "ceo@gunes.example",
        role=WorkspaceRole.ADMIN,
        language=language,
    )
    with transaction.atomic():
        admin_mail = compose_invitation(admin_invite.pk, language, NOW)
    assert isinstance(admin_mail, EmailMultiAlternatives)
    expected_role = (
        "Role: Workspace administrator"
        if language == "en"
        else "Rol: Çal\u0131şma alan\u0131 yöneticisi"
    )
    expected_support = "Pyracast support" if language == "en" else "Pyracast destek ekibi"
    assert expected_role in admin_mail.body
    assert expected_support in admin_mail.body
    assert "ops@pyracast.example" not in admin_mail.body


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_shortened_footer_and_due_line(language: str) -> None:
    system = make_system(approved=True)
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language=language,
        enabled=True,
        recipients=["reader@example.com"],
        now=NOW,
    )
    delivery = NotificationDelivery(
        schedule=schedule,
        scheduled_for=datetime(2026, 12, 21, 5, 0, tzinfo=UTC),
        preparation_deadline=datetime(2026, 12, 21, 5, 30, tzinfo=UTC),
    )
    with translation.override(language):
        assert due_line(delivery) == (
            "Sent late (due at 08:00)."
            if language == "en"
            else "Geç gönderildi (planlanan saat 08:00)."
        )
        assert reminder_footer() == FOOTERS[language]


@pytest.mark.django_db(transaction=True)
def test_compose_invitation_locks_only_invitation_row() -> None:
    import psycopg

    tenant = Tenant.objects.create(name="Hayat Kimya")
    inviter = User.objects.create_user(username="inviter", email="ali@hayat.example")
    Membership.objects.create(tenant=tenant, user=inviter, role=WorkspaceRole.ADMIN)
    invitation = invite_workspace_member(Member(inviter), tenant.pk, "ayse@hayat.example")
    with transaction.atomic():
        with CaptureQueriesContext(connection) as queries:
            message = compose_invitation(invitation.pk, "en", NOW)
        assert isinstance(message, EmailMultiAlternatives)
        lock_sql = [
            query["sql"]
            for query in queries
            if '"accounts_workspaceinvitation"' in query["sql"] and "FOR UPDATE" in query["sql"]
        ]
        assert lock_sql
        assert all('FOR UPDATE OF "accounts_workspaceinvitation"' in sql for sql in lock_sql)
        # Another transaction can still take FOR KEY SHARE on the workspace row (e.g. FK insert).
        params = connection.get_connection_params()
        with psycopg.connect(**params) as other, other.cursor() as cur:
            cur.execute(
                'SELECT id FROM "accounts_tenant" WHERE id = %s FOR KEY SHARE NOWAIT',
                (tenant.pk,),
            )
            assert cur.fetchone() == (tenant.pk,)
