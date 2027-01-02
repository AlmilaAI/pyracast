import json
from dataclasses import asdict, replace
from datetime import date, timedelta
from uuid import uuid4

import pytest
from django.core import mail
from django.db import IntegrityError, transaction

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import (
    Member,
    MethodOutput,
)
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.immutable_rows import replace_rows
from tests.support.metering import connect
from tests.support.method_email import fixed_stop_token as fixed_stop_token
from tests.support.method_issues import capacity_of, pending_slot, sample_stages
from tests.support.morning import (
    DAYS,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    morning_version,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_morning_stores_every_stage_as_part_of_each_issued_row(morning: Morning) -> None:
    morning.rows().values("stages").exists()
    morning.hold_previous()
    morning_version(morning)

    morning.cycle(REFERENCE + TICK)

    rows = list(morning.rows())
    assert [row.target_date for row in rows] == list(DAYS)
    for row in rows:
        assert row.status == "issued"
        assert row.steps is not None
        assert row.stages == json.loads(json.dumps(asdict(sample_stages(len(row.steps)))))
        assert row.stages["unity_mw"][0] == 0.1 + 0.2
        assert row.stages["corrected_mw"][0] is None

    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        morning.rows().filter(pk=rows[0].pk).update(stages=None)

    saved = list(morning.rows().values_list("pk", "configuration_id", "inputs", "steps", "stages"))
    configuration = morning.plant.current_configuration
    assert configuration is not None
    connect(morning.plant, morning.system.admin)
    revised = revise_plant(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.plant.region_id,
        morning.plant.pk,
        PlantParameters(
            name=morning.plant.name,
            production_start=configuration.production_start - timedelta(days=1),
        ),
    )
    assert revised.current_configuration_id != configuration.pk
    assert (
        list(morning.rows().values_list("pk", "configuration_id", "inputs", "steps", "stages"))
        == saved
    )


@pytest.mark.parametrize("status", ["attempts_exhausted", "no_configuration", "too_few_members"])
def test_a_day_that_cannot_issue_has_no_stage_record(morning: Morning, status: str) -> None:
    morning.now = WINDOW[-1] + TICK if status == "too_few_members" else REFERENCE
    job = pending_slot(morning.plant, REFERENCE)
    if status == "attempts_exhausted":
        job.status = "running"
        job.attempts = 5
        job.lease_token = uuid4()
        job.lease_expires_at = REFERENCE
        job.save()
    elif status == "no_configuration":
        configuration_id = morning.plant.current_configuration_id
        assert configuration_id is not None
        replace_rows(
            PlantConfiguration.objects.filter(pk=configuration_id), created_at=REFERENCE + TICK
        )
    else:
        from tests.support.method_issues import fake_version

        fake_version(morning.monkeypatch, status="too_few_members")

    deliver_method_issue(job.pk)

    assert list(morning.rows().values_list("status", "stages")) == [(status, None)] * len(DAYS)


def test_a_failed_issue_cannot_store_a_stage_record(morning: Morning) -> None:
    from pyracast.plants.models import MethodIssue

    with pytest.raises(IntegrityError, match="methodissue_stages_chk"), transaction.atomic():
        MethodIssue.objects.create(
            plant=morning.plant,
            configuration_id=morning.plant.current_configuration_id,
            facts=morning.facts,
            capacity=capacity_of(morning.plant),
            version="open-blend-v7",
            slot_at=REFERENCE,
            reference_at=REFERENCE,
            issued_at=REFERENCE,
            cutoff_at=REFERENCE + timedelta(days=1),
            target_date=TOMORROW,
            mode="paid",
            status="too_few_members",
            stages={"daylight": [True]},
        )


def _issue_and_send(morning: Morning) -> tuple[list[tuple[object, ...]], tuple[str, str, str]]:
    morning.cycle(REFERENCE + TICK)
    rows: list[tuple[object, ...]] = list(
        morning.rows().values_list("target_date", "status", "steps", "payloads")
    )
    send = REFERENCE + 20 * MINUTE
    morning.cycle(send)
    delivery = NotificationDelivery.objects.get(
        schedule__region=morning.system.region, scheduled_for=send
    )
    assert process_notification(delivery.pk, send)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.prepared_message is not None
    message = mail.outbox[-1]
    return rows, (str(message.subject), str(message.body), delivery.prepared_message["html"])


def test_an_unrecorded_day_keeps_its_forecast_and_email(
    fixed_stop_token: None, morning: Morning, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    from pyracast.method_forecasts.gate import gate_run
    from tests.support.morning import collect_point, hold_run

    morning_version(morning)
    morning.hold_previous()
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    collect_point(REFERENCE, REFERENCE)
    with transaction.atomic():
        expected_rows, expected_message = _issue_and_send(morning)
        assert list(morning.rows().values_list("target_date", flat=True)) == list(DAYS)
        assert morning.rows().filter(stages__isnull=False).count() == len(DAYS)
        transaction.set_rollback(True)
    mail.outbox.clear()

    forecast = issue.forecast

    def miss_tomorrow(
        calculation: Calculation, prepared: Prepared, days: tuple[date, ...]
    ) -> MethodOutput:
        output = forecast(calculation, prepared, days)
        return replace(
            output,
            days=tuple(
                replace(day, stages=None, stages_error=ArithmeticError("Stage capture failed"))
                if day.day == TOMORROW
                else day
                for day in output.days
            ),
        )

    morning.monkeypatch.setattr(issue, "forecast", miss_tomorrow)
    rows, message = _issue_and_send(morning)

    assert rows == expected_rows
    assert message == expected_message
    assert list(
        morning.rows().filter(stages__isnull=True).values_list("target_date", flat=True)
    ) == [TOMORROW]
    [failure] = [
        record.msg
        for record in pyracast_logs.records
        if isinstance(record.msg, dict) and record.msg.get("event") == "method_stages_unrecorded"
    ]
    assert failure["plant_id"] == morning.plant.pk
    assert failure["day"] == TOMORROW
    assert failure["error_type"] == "ArithmeticError"
