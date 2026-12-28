import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from django.conf import LazySettings
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.hosted_weather.grid_changes import GRID_CHANGE_LOCK_SPACE
from pyracast.hosted_weather.models import HostedRun
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import MethodIssue
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.method_email import stable_workbook as stable_workbook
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
    added = [inputs.pop(name) for name in ("meter_state", "daylight", "weather_arrived_at")]
    assert isinstance(added[0], dict)
    assert all(added[1:])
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
            key: value
            for key, value in row.diagnostics.items()
            if key not in ("compute_seconds", "past")
        },
    }


def sent_message(when: datetime, region_id: int) -> tuple[dict[str, Any], int]:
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
    record = {
        "scheduled_for": when,
        "subject": message.subject,
        "text": message.body.replace(link, "/app/w/1/plants/1/"),
        "html": html.replace(link, "/app/w/1/plants/1/"),
        "workbook": list(attached_sheet(message).values),
    }
    return record, len(queries)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_morning_issues_and_the_email_match_the_record(
    morning: Morning, fixed_stop_token: None
) -> None:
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
    assert sum(f"pg_advisory_xact_lock({GRID_CHANGE_LOCK_SPACE}," in q for q in sql) == 8
    for direction in ("ASC", "DESC"):
        neighbours = (
            f'ORDER BY "hosted_weather_hostedrun"."first_hour" {direction}, '
            f'"hosted_weather_hostedrun"."version" {direction}'
        )
        assert sum(neighbours in q for q in sql) == 4
    assert sum('INSERT INTO "hosted_weather_weatherpurchaseattempt"' in q for q in sql) == 4
    assert sum('UPDATE "hosted_weather_weatherpurchaseattempt"' in q for q in sql) == 8
    assert sum('FROM "hosted_weather_hostedrun"' in q and '"ghi"' in q for q in sql) == 1
    assert len(sql) <= 405
    rows = list(morning.rows())
    assert len(rows) == 3
    assert all(row.status == "issued" for row in rows)
    assert all(row.stages is not None for row in rows)
    weather_ranks = {
        pk: rank
        for rank, pk in enumerate(HostedRun.objects.order_by("pk").values_list("pk", flat=True), 1)
    }
    when = REFERENCE + 20 * MINUTE
    morning.cycle(when)
    email, email_statements = sent_message(when, morning.system.region.pk)
    assert email_statements <= 120
    record = {
        "issues": [issue_figures(row, weather_ranks) for row in rows],
        "email": email,
    }
    actual = (
        json.dumps(record, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )
    assert actual == GOLDEN.read_text(encoding="utf-8")


def test_morning_mail_omits_assumed_state_and_outage_prompt_for_whole_plant(
    morning: Morning,
) -> None:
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
    for language, header in (("en", "Hour  MWh"), ("tr", "Saat  MWh")):
        delivery.language = language
        message = render_message(delivery, context, prepared_at=when, stale=False)
        html = str(message.alternatives[0][0])
        assert header in message.body
        for unwanted in ("Assumes:", "Varsay\u0131m:", "whole plant in service", "/outages/"):
            assert unwanted not in message.body
            assert unwanted not in html


def _crossing_result(settings: LazySettings, order: str) -> dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor

    import httpx
    from django.core.management import call_command
    from django.db import connections

    from pyracast.hosted_weather.models import MorningOpportunity, WeatherPurchaseAttempt
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
    from tests.support.late_morning import SECOND, plant_at_the_same_point
    from tests.support.morning import ICON, WINDOW, is_gate, make_morning, morning_version, weather
    from tests.support.weather_accounts import seed_services

    call_command("flush", verbosity=0, interactive=False)
    seed_services()
    mail.outbox.clear()
    with pytest.MonkeyPatch.context() as patch:
        scene = make_morning(patch, settings)
        morning_version(scene)
        if order != "alone":
            plant_at_the_same_point(scene)

        def reply(request: httpx.Request) -> httpx.Response:
            if is_gate(request, ICON) and scene.now < WINDOW[1]:
                scene.now = WINDOW[1] + 2 * SECOND
                return weather(request, missing=57)
            return weather(request)

        def private(job: int) -> None:
            try:
                deliver_method_issue(job)
            finally:
                connections.close_all()

        scene.transport(reply)
        for at in (WINDOW[1] - TICK, WINDOW[2] + TICK):
            scene.cycle(at, deliver=False)
            deliver_morning_opportunity(MorningOpportunity.objects.get(status="pending").pk)
            jobs = list(MethodSlotJob.objects.order_by("plant_id").values_list("pk", flat=True))
            if order == "together":
                with ThreadPoolExecutor(max_workers=2) as workers:
                    list(workers.map(private, jobs))
            else:
                for job in reversed(jobs) if order == "b-first" else jobs:
                    deliver_method_issue(job)
        rows = list(scene.rows())
        assert len(rows) == 3
        assert all(row.status == "issued" for row in rows)
        when = REFERENCE + 20 * MINUTE
        scene.cycle(when)
        message, message_statements = sent_message(when, scene.system.region.pk)
        assert len(scene.received) == 5
        ids = {pk: pk for pk in HostedRun.objects.values_list("pk", flat=True)}
        return {
            "checks": list(scene.checks().values("check_at", "runs", "issued", "late_days")),
            "calls": list(
                WeatherPurchaseAttempt.objects.order_by("pk").values_list(
                    "item__latitude",
                    "item__longitude",
                    "item__mode",
                    "item__contract_sha256",
                    "item__model",
                    "item__first_hour",
                    "purpose",
                    "opportunity_at",
                    "armed_at",
                )
            ),
            "views": list(
                MorningOpportunity.objects.order_by("check_at").values_list(
                    "check_at", "snapshot_at", "runs", "weather_ids", "outcomes"
                )
            ),
            "issues": [issue_figures(row, ids) for row in rows],
            "message": message,
            "message_statements": message_statements,
            "attachments": mail.outbox[-1].attachments,
        }


def test_partial_crossing_preserves_every_private_issue_and_mail_byte(
    settings: LazySettings, stable_workbook: None, fixed_stop_token: None
) -> None:
    alone = _crossing_result(settings, "alone")
    for order in ("a-first", "b-first", "together"):
        together = _crossing_result(settings, order)
        for surface, expected in alone.items():
            assert together[surface] == expected, (order, surface)


def test_each_prepared_day_names_its_issue_and_no_value_the_mail_leaves_out(
    morning: Morning,
) -> None:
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
    assert {"assumed_state", "forecast_basis"}.isdisjoint(report)
    for day in report["days"]:
        assert day["issue_id"]
        assert {"assumed_state", "forecast_basis"}.isdisjoint(day)
