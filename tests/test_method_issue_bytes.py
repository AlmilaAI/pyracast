import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.hosted_weather.models import HostedRun
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import MethodIssue
from tests.support.method_issues import fake_version
from tests.support.morning import MINUTE, REFERENCE, TICK, Morning
from tests.support.morning import morning as morning
from tests.support.notifications import attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)

GOLDEN = Path(__file__).parent / "fixtures" / "method_issues" / "morning_issue_and_email.json"


def issue_figures(row: MethodIssue, weather_ranks: dict[int, int]) -> dict[str, Any]:
    assert row.payloads is not None
    for payload in row.payloads.values():
        assert payload["configuration"]["id"] == row.configuration_id
        payload["configuration"]["id"] = 1
    inputs = row.inputs
    inputs["weather_ids"] = [weather_ranks[pk] for pk in inputs["weather_ids"]]
    for target in inputs["target_runs"].values():
        target["id"] = weather_ranks[target["id"]]
    assert inputs["meter_snapshot_ids"] == []
    return {
        "status": row.status,
        "mode": row.mode,
        "origin": row.origin,
        "version": row.version,
        "target_date": row.target_date,
        "slot_at": row.slot_at,
        "reference_at": row.reference_at,
        "cutoff_at": row.cutoff_at,
        "issued_at": row.issued_at,
        "payloads": row.payloads,
        "outage_scenarios": row.outage_scenarios,
        "steps": row.steps,
        "inputs": inputs,
        "diagnostics": {
            key: value for key, value in row.diagnostics.items() if key != "compute_seconds"
        },
    }


def sent_message(when: datetime, region_id: int) -> dict[str, Any]:
    delivery = NotificationDelivery.objects.get(schedule__region_id=region_id, scheduled_for=when)
    with CaptureQueriesContext(connection) as queries:
        delivered = process_notification(delivery.pk, when)
        assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.prepared_message is not None
    message = mail.outbox[-1]
    assert isinstance(message, EmailMultiAlternatives)
    ((html, mimetype),) = message.alternatives
    assert mimetype == "text/html"
    assert isinstance(html, str)
    schedule = delivery.schedule
    link = f"/app/w/{schedule.region.tenant_id}/plants/{schedule.region_id}/"
    return {
        "scheduled_for": when,
        "subject": message.subject,
        "text": message.body.replace(link, "/app/w/1/plants/1/"),
        "html": html.replace(link, "/app/w/1/plants/1/"),
        "workbook": list(attached_sheet(message).values),
        "statements": len(queries),
    }


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_morning_issues_and_both_emails_match_the_record(morning: Morning) -> None:
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    job_id = morning.job().pk
    with CaptureQueriesContext(connection) as queries:
        deliver_method_issue(job_id)
    sql = [query["sql"] for query in queries]
    assert sum('INSERT INTO "hosted_weather_hostedrunevidence"' in q for q in sql) == 4
    assert sum('FROM "hosted_weather_hostedrunevidence"' in q for q in sql) == 4
    assert sum('INSERT INTO "hosted_weather_hostedrunavailability"' in q for q in sql) == 4
    assert sum('MAX("hosted_weather_hostedrun"."version")' in q for q in sql) == 0
    assert sum('ORDER BY "hosted_weather_hostedrun"."version" DESC' in q for q in sql) == 4
    assert sum('INSERT INTO "hosted_weather_weatherpurchaseattempt"' in q for q in sql) == 4
    assert sum('UPDATE "hosted_weather_weatherpurchaseattempt"' in q for q in sql) == 8
    assert sum('FROM "hosted_weather_hostedrun"' in q and '"ghi"' in q for q in sql) == 2
    rows = list(morning.rows())
    assert len(rows) == 3
    assert all(row.status == "issued" for row in rows)
    assert all(row.stages is not None for row in rows)
    weather_ranks = {
        pk: rank
        for rank, pk in enumerate(HostedRun.objects.order_by("pk").values_list("pk", flat=True), 1)
    }
    emails = []
    for minutes in (20, 80):
        when = REFERENCE + minutes * MINUTE
        morning.cycle(when)
        emails.append(sent_message(when, morning.system.region.pk))
    record = {
        "issues": [issue_figures(row, weather_ranks) for row in rows],
        "issue_statements": len(queries),
        "emails": emails,
    }
    actual = (
        json.dumps(record, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )
    assert actual == GOLDEN.read_text(encoding="utf-8")


def test_morning_mail_names_the_whole_plant_in_both_languages(morning: Morning) -> None:
    from pyracast.notifications.mail import render_message
    from pyracast.notifications.preparation import compose

    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK)
    when = REFERENCE + 20 * MINUTE
    morning.cycle(when)
    delivery = NotificationDelivery.objects.get(
        schedule__region_id=morning.system.region.pk, scheduled_for=when
    )
    context = compose(delivery, when).context
    for language, line in (
        ("en", "Assumes: whole plant in service (100 MWp of panel capacity) since 30 Nov 2026"),
        (
            "tr",
            "Varsay\u0131m: 30 Kas\u0131m 2026 tarihinden beri santralin tamam\u0131 devrede "
            "(100 MWp panel gücü)",
        ),
    ):
        delivery.language = language
        message = render_message(delivery, context, prepared_at=when, stale=False)
        assert line in message.body
        day = "30 Nov 2026" if language == "en" else "30 Kas\u0131m 2026"
        formatted = line.replace(day, day.replace(" ", "\xa0")).replace(" MWp", "\xa0MWp")
        assert formatted in str(message.alternatives[0][0])
        assert "/outages/" not in message.body


def test_each_prepared_day_carries_its_issued_basis(morning: Morning) -> None:
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)
    when = REFERENCE + 20 * MINUTE
    morning.cycle(when)
    sent_message(when, morning.system.region.pk)
    delivery = NotificationDelivery.objects.get(
        schedule__region=morning.system.region, scheduled_for=when
    )
    assert delivery.prepared_message
    report = delivery.prepared_message["report_context"]
    assert report["tenant_id"] == morning.system.tenant.pk
    assert "assumed_state" not in report
    for day in report["days"]:
        assert day["issue_id"]
        assert day["assumed_state"]
        assert day["forecast_basis"]["limit_mw"] == day["normal"]["limit_mw"]
