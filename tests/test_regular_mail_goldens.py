import base64
import hashlib
import json
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.capacity_in_service import dated_facts_in_service
from pyracast.incidents.evidence import partial_outages, pinned_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.capacity import Row, capacity_rows
from pyracast.plants.models import (
    IssueVersionReason,
    MethodIssue,
    MethodIssueVersion,
    Plant,
    PlantMethodFacts,
)
from pyracast.plants.operations import set_plant_forecast_interval
from tests.support.domain import System
from tests.support.invariants import stored_again
from tests.support.method_email import MORNING, TODAY, TOMORROW, issue
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.notifications import SLOT

GOLDEN_PATH = (
    Path(__file__).parent / "fixtures" / "method_issues" / "regular_mail_base_goldens.json"
)


def _merge_pinned_losses(row: MethodIssue, zone: str, *records: PlantIncident) -> MethodIssue:
    ids = [record.revisions.get(revision=record.revision).pk for record in records]
    partial = partial_outages(pinned_incidents(row.plant_id, ids))
    assert row.configuration is not None
    facts = dated_facts_in_service(
        capacity_rows(row.capacity), partial, zone, row.configuration.measurement_basis
    )
    existing = dict(row.inputs) if isinstance(row.inputs, dict) else {}
    existing_site = dict(existing.get("site", {})) if isinstance(existing.get("site"), dict) else {}
    merged = {
        **existing,
        "site": {**existing_site, "timezone": zone},
        "incident_revision_ids": ids,
        "facts_sha256": facts_digest(facts),
    }
    return stored_again(row, inputs=merged)


def _attach_quarter_payload(row: MethodIssue, target_day: date, hour_power: float) -> MethodIssue:
    assert row.payloads is not None
    hourly = deepcopy(row.payloads["60"])
    start, end = local_day_bounds(target_day, "Europe/Istanbul")
    daylight_start = start + timedelta(hours=9)
    daylight_end = daylight_start + timedelta(hours=2)
    step = timedelta(minutes=15)
    quarters = []
    cursor = start
    while cursor < end:
        stop = cursor + step
        energy = (hour_power * 0.25) if daylight_start <= cursor < daylight_end else 0.0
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
    quarter_payload = deepcopy(hourly)
    quarter_payload["start"] = start.isoformat()
    quarter_payload["end"] = end.isoformat()
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = quarters
    return stored_again(row, payloads={"15": quarter_payload, "60": hourly})


def _setup_state(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
    *,
    state: str,
    language: str,
) -> tuple[NotificationDelivery, MethodIssue, MethodIssue]:
    system, plant, delivery, facts = method_email
    zone = system.region.timezone
    delivery.language = language
    delivery.save(update_fields=("language",))
    earliest_issue_at = MORNING - timedelta(days=1)
    enrol_capacity(
        plant,
        system.admin,
        earliest_issue_at - timedelta(hours=2),
        (Row(1, HISTORY_FROM, 100, 130.48, 28),),
    )
    records: list[PlantIncident] = []
    if state == "pinned_partial_loss":
        monkeypatch.setattr(timezone, "now", lambda: earliest_issue_at - timedelta(hours=1))
        records.append(
            save_incident(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                kind="inverter",
                title="Private panel fault",
                notes="Private technician note",
                starts_at=local_day_bounds(TODAY - timedelta(days=2), zone)[0],
                ends_at=None,
                effect="reduced_capacity",
                stations_out=[],
                available_dc_mw=122.0,
            )
        )
    today_issue = _merge_pinned_losses(issue(facts, TODAY, earliest_issue_at, 55), zone, *records)
    tomorrow_issue = _merge_pinned_losses(issue(facts, TOMORROW, MORNING, 70), zone, *records)
    if state == "quarter_plant":
        today_issue = _attach_quarter_payload(today_issue, TODAY, 55.0)
        tomorrow_issue = _attach_quarter_payload(tomorrow_issue, TOMORROW, 70.0)
        set_plant_forecast_interval(
            Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 15
        )
    return delivery, today_issue, tomorrow_issue


def _extract_composed(message: EmailMultiAlternatives) -> dict[str, Any]:
    ((html, mimetype),) = message.alternatives
    assert mimetype == "text/html"
    assert isinstance(html, str)
    ((filename, content, _mime),) = message.attachments
    assert isinstance(filename, str)
    assert isinstance(content, bytes)
    return {
        "subject": str(message.subject),
        "body": str(message.body),
        "html": html,
        "attachment_name": filename,
        "attachment_base64": base64.b64encode(content).decode("ascii"),
        "xlsx_sha256": hashlib.sha256(content).hexdigest(),
    }


def _assert_matches_golden(message: EmailMultiAlternatives, expected: dict[str, Any]) -> None:
    actual = _extract_composed(message)
    assert actual["subject"] == expected["subject"]
    assert actual["body"] == expected["body"]
    assert actual["html"] == expected["html"]
    assert actual["attachment_name"] == expected["attachment_name"]
    assert actual["xlsx_sha256"] == expected["xlsx_sha256"]
    assert base64.b64decode(actual["attachment_base64"]) == base64.b64decode(
        expected["attachment_base64"]
    )


@pytest.mark.django_db(transaction=True, reset_sequences=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("state", ["unversioned", "quarter_plant", "pinned_partial_loss"])
def test_regular_mail_matches_base_captured_goldens(
    fixed_stop_token: None,
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    language: str,
) -> None:
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))[f"{state}_{language}"]
    delivery, _, _ = _setup_state(method_email, monkeypatch, state=state, language=language)
    assert process_notification(delivery.pk, SLOT)
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    _assert_matches_golden(message, expected)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_equal_figure_committed_version_matches_unversioned_base_golden_byte_for_byte(
    fixed_stop_token: None,
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
) -> None:
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))[f"unversioned_{language}"]
    delivery, today_issue, tomorrow_issue = _setup_state(
        method_email, monkeypatch, state="unversioned", language=language
    )
    today_ver = MethodIssueVersion.objects.create(
        issue=today_issue,
        plant_id=today_issue.plant_id,
        capacity=today_issue.capacity,
        version_number=1,
        call_fingerprint="1" * 64,
        day_fingerprint="a" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=SLOT - timedelta(minutes=2),
        committed_at=SLOT - timedelta(minutes=1),
        inputs=deepcopy(today_issue.inputs),
        diagnostics=deepcopy(today_issue.diagnostics),
        payloads=deepcopy(today_issue.payloads),
        steps=deepcopy(today_issue.steps),
        stages=deepcopy(today_issue.stages),
    )
    tomorrow_ver = MethodIssueVersion.objects.create(
        issue=tomorrow_issue,
        plant_id=tomorrow_issue.plant_id,
        capacity=tomorrow_issue.capacity,
        version_number=1,
        call_fingerprint="2" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=SLOT - timedelta(minutes=2),
        committed_at=SLOT - timedelta(minutes=1),
        inputs=deepcopy(tomorrow_issue.inputs),
        diagnostics=deepcopy(tomorrow_issue.diagnostics),
        payloads=deepcopy(tomorrow_issue.payloads),
        steps=deepcopy(tomorrow_issue.steps),
        stages=deepcopy(tomorrow_issue.stages),
    )
    assert process_notification(delivery.pk, SLOT)
    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    _assert_matches_golden(message, expected)
    delivery.refresh_from_db()
    assert delivery.today_issue_version_id == today_ver.pk
    assert delivery.method_issue_version_id == tomorrow_ver.pk
    assert delivery.today_overlay_revision_ids == []
    assert delivery.tomorrow_overlay_revision_ids == []
    assert delivery.today_served_minutes == 60
    assert delivery.tomorrow_served_minutes == 60
    assert delivery.today_update_status == ""
    assert delivery.tomorrow_update_status == ""
