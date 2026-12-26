import json
import re
from datetime import UTC, datetime, timedelta
from functools import partial
from io import StringIO
from typing import cast

import httpx
import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.test import Client

from pyracast.forecast_method.contract import Member
from pyracast.method_forecasts import fetching, gate, morning_opportunities, runtime
from pyracast.method_forecasts.fetching import RunRecord
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.openmeteo.client import OpenMeteoError
from tests.support import morning as morning_support
from tests.support.hosted_weather import recorded_history
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAY,
    DAYS,
    GATE_ICON,
    GFS,
    ICON,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    is_gate,
    is_previous,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.openmeteo import empty_run
from tests.support.weather_loads import verified_absence

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]
PREVIOUS = datetime(2026, 12, 2, 18, tzinfo=UTC)


def empty_answer(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=empty_run(recorded_history(request).json()))


def setup_morning(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)


def window(morning: Morning) -> list[int]:
    counts = []
    for check in WINDOW:
        seen = len(morning.received)
        morning.cycle(check + TICK)
        counts.append(len(morning.received) - seen)
    return counts


def previous_record(morning: Morning) -> RunRecord:
    records: list[RunRecord] = morning.checks().get(check_at=WINDOW[-1]).runs
    (record,) = [
        row for row in records if row["member"] == ICON and row["run"] == PREVIOUS.isoformat()
    ]
    assert record["day"] == AFTER.isoformat()
    return record


def test_last_window_uses_evening_icon_once_and_catch_up_preserves_the_sent_email(
    fixed_stop_token: None,
    morning: Morning,
) -> None:
    setup_morning(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON) and morning.now < CATCH_UP[0]:
            return empty_answer(request)
        return weather(request)

    morning.transport(answer)
    assert window(morning) == [4, 1, 2]
    assert is_gate(morning.received[-2], ICON)
    assert is_previous(morning.received[-1])
    final = morning.checks().get(check_at=WINDOW[-1])
    assert final.late_days == [day.isoformat() for day in DAYS]
    assert [
        (run["day"], run["outcome"], run["requested"])
        for run in final.runs
        if run["member"] == ICON and run["run"] == GATE_ICON.isoformat()
    ] == [(day.isoformat(), "empty", True) for day in DAYS]
    previous = previous_record(morning)
    assert (previous["outcome"], previous["requested"], previous["version"]) == (
        "complete",
        True,
        1,
    )
    assert final.issued[-1]["fallbacks"] == {ICON.value: "empty"}
    assert list(morning.rows().values_list("target_date", "slot_at", "issued_at")) == [
        (day, REFERENCE, WINDOW[-1] + TICK) for day in DAYS
    ]
    for day, run in ((TODAY, GATE_ICON - DAY), (TOMORROW, GATE_ICON - DAY), (AFTER, PREVIOUS)):
        issued = morning.rows().get(target_date=day)
        assert issued.inputs["target_runs"][ICON]["initialised_at"] == run.isoformat()
    assert set(morning.rows().get(target_date=AFTER).inputs["target_runs"]) == set(Member)

    for allowed in (True, False):
        morning.monkeypatch.setattr(fetching, "REQUEST_PREVIOUS", allowed)
        output = StringIO()
        call_command(
            "forecast_method_status",
            username=morning.system.admin.username,
            plant_id=morning.plant.pk,
            export_inputs=REFERENCE,
            stdout=output,
        )
        replay = json.loads(output.getvalue())
        assert replay["digests_equal"] is True
        assert [
            target["initialised_at"]
            for call in replay["calls"]
            for target in call["inputs"]["runs"]
            if target["member"] == ICON and target["day"] == AFTER.isoformat()
        ] == [PREVIOUS.isoformat()]

    send = REFERENCE + timedelta(minutes=20)
    morning.cycle(send)
    delivery = NotificationDelivery.objects.get(scheduled_for=send)
    assert process_notification(delivery.pk, send)
    delivery.refresh_from_db()
    issue = morning.rows().get(target_date=TOMORROW, slot_at=REFERENCE)
    assert (delivery.status, delivery.forecast_kind, delivery.method_issue_id) == (
        "sent",
        "current",
        issue.pk,
    )
    sent_at = delivery.sent_at
    (message,) = mail.outbox
    rich_message = cast(EmailMultiAlternatives, message)
    email_text = " ".join(
        str(part)
        for part in (message.subject, message.body, *(p[0] for p in rich_message.alternatives))
    )
    assert not re.search(r"\b(icon|gfs|aifs)\b|ecmwf|open.?meteo|dwd", email_text, re.I)
    client = Client()
    client.force_login(morning.system.member)
    path = (
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/forecast/"
    )
    response = client.get(path, {"date": TOMORROW.isoformat(), "resolution_minutes": "60"})
    assert response.status_code == 200
    assert not re.search(
        r"\b(icon|gfs|aifs)\b|ecmwf|open.?meteo|dwd", response.content.decode(), re.I
    )
    deliveries = NotificationDelivery.objects.filter(schedule=delivery.schedule)
    planned_before_catch_up = set(deliveries.values_list("pk", "scheduled_for"))

    morning.monkeypatch.setattr(fetching, "REQUEST_PREVIOUS", True)
    morning.cycle(CATCH_UP[0] + TICK)
    assert len(morning.received) == 8
    assert sum(map(is_previous, morning.received)) == 1
    assert is_gate(morning.received[-1], ICON)
    recovered = morning.rows().filter(slot_at=CATCH_UP[0])
    assert [
        (row.target_date, row.inputs["target_runs"][ICON]["initialised_at"]) for row in recovered
    ] == [(day, GATE_ICON.isoformat()) for day in DAYS]
    delivery.refresh_from_db()
    assert (delivery.method_issue_id, delivery.sent_at) == (issue.pk, sent_at)
    assert set(deliveries.values_list("pk", "scheduled_for")) == planned_before_catch_up
    assert mail.outbox == [message]

    morning.monkeypatch.setattr(
        "pyracast.method_forecasts.management.commands.forecast_method_status.timezone.now",
        lambda: REFERENCE.replace(hour=9, minute=25),
    )
    output = StringIO()
    call_command(
        "forecast_method_status",
        username=morning.system.admin.username,
        plant_id=morning.plant.pk,
        arrivals=True,
        days=1,
        stdout=output,
    )
    summary = json.loads(output.getvalue())
    icon = summary["members"][ICON.value]
    assert icon["gate"]["requests"] == {"count": 4, "of_checks": 4}
    assert icon["previous"]["requests"] == {"count": 1, "of_checks": 1}
    for horizon in ("today", "tomorrow", "day_after"):
        assert icon["gate"]["horizons"][horizon]["complete_at"]["06:25"] == 1
    assert summary["rungs"]["today"][ICON]["held_older"] == 1
    assert summary["rungs"]["tomorrow"][ICON]["held_older"] == 1
    assert summary["rungs"]["day_after"][ICON]["previous_cycle"] == 1
    assert summary["emails"] == {"mornings_sent": 1, "with_fallback": 1}


@pytest.mark.parametrize(
    ("last_gfs", "outcome", "requested"),
    [
        ("cooldown", "skipped_retry_after", False),
        ("slow", "transient", False),
        ("ready", "complete", True),
    ],
)
def test_gate_requests_finish_before_the_previous_cycle(
    morning: Morning, last_gfs: str, outcome: str, requested: bool
) -> None:
    setup_morning(morning)
    elapsed = 0.0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        if morning.now >= WINDOW[-1] and last_gfs == "slow":
            elapsed += 24.0
        if is_gate(request, ICON):
            return empty_answer(request)
        if is_gate(request, GFS):
            if morning.now < WINDOW[-1]:
                return verified_absence(request)
            if last_gfs == "cooldown":
                return httpx.Response(429, headers={"Retry-After": "600"})
        return weather(request)

    morning.transport(answer)
    morning.monkeypatch.setattr(
        morning_support,
        "deliver_method_issue",
        partial(runtime.deliver_method_issue, monotonic=lambda: elapsed),
    )
    morning.monkeypatch.setattr(
        morning_support,
        "deliver_morning_opportunity",
        partial(morning_opportunities.deliver_morning_opportunity, monotonic=lambda: elapsed),
    )
    assert window(morning) == [4, 2, 3 if requested else 2]
    last = morning.received[-(3 if requested else 2) :]
    assert is_gate(last[0], ICON)
    assert is_gate(last[1], GFS)
    assert not requested or is_previous(last[2])
    previous = previous_record(morning)
    assert (previous["outcome"], previous["requested"]) == (outcome, requested)
    assert list(morning.rows().values_list("status", flat=True)) == ["issued"] * 3
    runs = morning.rows().get(target_date=AFTER).inputs["target_runs"]
    if requested:
        assert runs[ICON]["initialised_at"] == PREVIOUS.isoformat()
        assert runs[GFS]["initialised_at"] == GATE_ICON.isoformat()
    else:
        assert ICON not in runs


@pytest.mark.parametrize(
    ("kind", "outcome"),
    [("partial", "partial"), ("refused", "refused_400"), ("empty", "empty"), ("held", "held")],
)
def test_previous_cycle_outcomes_do_not_retire_the_gate(
    morning: Morning, kind: str, outcome: str
) -> None:
    setup_morning(morning)
    held = kind == "held"
    if held:
        hold_run(ICON, PREVIOUS, PREVIOUS + timedelta(hours=5, minutes=30))

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON):
            return empty_answer(request)
        if is_previous(request):
            if kind == "partial":
                return weather(request, missing=63)
            if kind == "refused":
                return verified_absence(request)
            return empty_answer(request)
        return weather(request)

    morning.transport(answer)
    assert window(morning) == [4, 1, 1 if held else 2]
    previous = previous_record(morning)
    assert (previous["outcome"], previous["requested"]) == (outcome, not held)
    rows = morning.rows()
    target_runs = rows.get(target_date=AFTER).inputs["target_runs"]
    if held:
        assert target_runs[ICON]["initialised_at"] == PREVIOUS.isoformat()
        assert (
            rows.get(target_date=TOMORROW).inputs["target_runs"][ICON]["initialised_at"]
            == (GATE_ICON - DAY).isoformat()
        )
    else:
        assert ICON not in target_runs
    assert morning.checks().get(check_at=WINDOW[-1]).issued[-1]["fallbacks"] == {
        ICON.value: "empty"
    }

    for check_at in CATCH_UP:
        morning.cycle(check_at + TICK)
        assert is_gate(morning.received[-1], ICON)
    assert sum(map(is_previous, morning.received)) == int(not held)
    assert len(morning.received) == (6 if held else 7) + len(CATCH_UP)
    assert all(
        run["member"] != ICON or run["run"] != PREVIOUS.isoformat()
        for check in morning.checks().filter(check_at__gt=WINDOW[-1])
        for run in check.runs
    )


def test_key_refusal_records_the_previous_cycle_without_requesting_it(morning: Morning) -> None:
    setup_morning(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON):
            return httpx.Response(401) if morning.now >= WINDOW[-1] else verified_absence(request)
        return weather(request)

    morning.transport(answer)
    assert window(morning) == [4, 1, 1]
    previous = previous_record(morning)
    assert (previous["outcome"], previous["requested"]) == ("key_refused", False)
    assert morning.job().available_at == CATCH_UP[0]


@pytest.mark.parametrize(("status", "outcome"), [(401, "key_refused"), (429, "transient")])
def test_failure_of_the_previous_cycle_stops_requests_under_the_ordinary_policy(
    morning: Morning, status: int, outcome: str
) -> None:
    setup_morning(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON):
            return empty_answer(request)
        if is_previous(request):
            return httpx.Response(status, headers={"Retry-After": "3600"} if status == 429 else {})
        return weather(request)

    morning.transport(answer)
    assert window(morning) == [4, 1, 2]
    assert is_previous(morning.received[-1])
    record = previous_record(morning)
    assert (record["outcome"], record["requested"]) == (outcome, True)
    job = morning.job()
    assert job.available_at == CATCH_UP[0]
    if status == 429:
        assert job.requests_blocked_until == WINDOW[-1] + TICK + timedelta(hours=1)
    assert morning.rows().count() == 3

    morning.cycle(CATCH_UP[0] + TICK)
    assert len(morning.received) == 7
    if status == 429:
        assert {run["outcome"] for run in morning.checks().get(check_at=CATCH_UP[0]).runs} == {
            "skipped_retry_after"
        }


@pytest.mark.parametrize("kind", ["resumed", "disabled", "only-today", "complete"])
def test_previous_cycle_request_requires_the_final_paid_check_and_missing_day_after(
    morning: Morning, kind: str
) -> None:
    setup_morning(morning)
    if kind == "disabled":
        morning.monkeypatch.setattr(fetching, "REQUEST_PREVIOUS", False, raising=False)

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON):
            if kind in ("resumed", "disabled"):
                return empty_answer(request)
            if kind == "only-today":
                return weather(request, missing=9)
        return weather(request)

    morning.transport(answer)
    if kind == "resumed":
        for check_at in WINDOW[:-1]:
            morning.cycle(check_at + TICK)
        morning.cycle(CATCH_UP[0] + TICK)
        assert len(morning.received) == 6
    else:
        assert sum(window(morning)) == (4 if kind == "complete" else 6)
    assert not any(map(is_previous, morning.received))
    assert all(
        run["member"] != ICON or run["run"] != PREVIOUS.isoformat()
        for check in morning.checks()
        for run in check.runs
    )
    if kind in ("resumed", "disabled"):
        assert ICON not in morning.rows().get(target_date=AFTER).inputs["target_runs"]


def test_a_held_only_catch_up_remembers_the_gate_miss_after_observing_the_previous_cycle(
    morning: Morning,
) -> None:
    setup_morning(morning)
    morning.transport(
        lambda request: empty_answer(request) if is_gate(request, ICON) else weather(request)
    )
    assert window(morning) == [4, 1, 2]
    assert previous_record(morning)["outcome"] == "complete"

    def unavailable() -> None:
        raise OpenMeteoError("paid_mode_required", retryable=False)

    with morning.monkeypatch.context() as patch:
        patch.setattr(morning_opportunities, "configured_access", unavailable)
        morning.cycle(CATCH_UP[0] + TICK)
    retry = morning.job().available_at
    morning.cycle(retry + TICK)

    assert len(morning.received) == 7
    check = morning.checks().get(check_at=CATCH_UP[0])
    (record,) = [
        row for row in check.runs if row["member"] == ICON and row["day"] == AFTER.isoformat()
    ]
    assert (record["run"], record["outcome"], record["requested"]) == (
        GATE_ICON.isoformat(),
        "empty",
        False,
    )


def test_evening_runs_of_both_models_serve_every_day_from_their_day_on(morning: Morning) -> None:
    morning.monkeypatch.setattr(gate, "EVENING_STANDS_IN_FROM", TODAY)
    setup_morning(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        late = is_gate(request, ICON) or is_gate(request, GFS)
        return empty_answer(request) if late else weather(request)

    morning.transport(answer)
    assert window(morning) == [4, 2, 4]

    last = morning.received[-4:]
    assert [is_gate(last[0], ICON), is_gate(last[1], GFS)] == [True, True]
    assert [(r.url.params["models"], r.url.params["run"]) for r in last[2:]] == [
        (member, "2026-12-02T18:00") for member in (ICON, GFS)
    ]
    for row in morning.rows():
        used = [row.inputs["target_runs"][member]["initialised_at"] for member in (ICON, GFS)]
        assert used == [PREVIOUS.isoformat()] * 2
    output = StringIO()
    call_command(
        "forecast_method_status",
        username=morning.system.admin.username,
        plant_id=morning.plant.pk,
        export_inputs=REFERENCE,
        stdout=output,
    )
    assert json.loads(output.getvalue())["digests_equal"] is True


def test_failed_evening_run_leaves_the_run_of_the_day_before(morning: Morning) -> None:
    morning.monkeypatch.setattr(gate, "EVENING_STANDS_IN_FROM", TODAY)
    setup_morning(morning)
    morning.transport(
        lambda request: (
            empty_answer(request)
            if is_gate(request, ICON) or is_previous(request)
            else weather(request)
        )
    )
    # The evening run is asked once for all three days.
    assert window(morning) == [4, 1, 2]

    runs = {row.target_date: row.inputs["target_runs"] for row in morning.rows()}
    assert runs[TOMORROW][ICON]["initialised_at"] == (GATE_ICON - DAY).isoformat()
    assert ICON not in runs[AFTER]
