import json
from collections.abc import Mapping
from dataclasses import asdict
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from django.core import mail
from django.db import IntegrityError, transaction

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method import open_blend
from pyracast.forecast_method.analog import AnalogDay
from pyracast.forecast_method.contract import (
    BoolArray,
    ChainMatrices,
    FloatArray,
    Member,
    MethodInput,
    MethodOutput,
    Site,
)
from pyracast.forecast_method.method import forecast as method_forecast
from pyracast.forecast_method.open_blend import World
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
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
from tests.support.open_blend import fixed_weather_inputs

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import DayStages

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
        PlantConfiguration.objects.filter(pk=configuration_id).update(created_at=REFERENCE + TICK)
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
            version="open-blend-v2",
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
    capture = open_blend._stages

    def forecast(version: str, inputs: MethodInput) -> MethodOutput:
        synthetic = fixed_weather_inputs(
            inputs.target_days, 77, Site(39, 35, 1000), inputs.plant.timezone
        )
        return method_forecast(version, synthetic)

    morning.monkeypatch.setattr(issue, "forecast", forecast)
    from pyracast.method_forecasts.gate import gate_run
    from tests.support.morning import collect_point, hold_run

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

    def miss_tomorrow(
        world: World,
        chains: Mapping[Member, ChainMatrices],
        used: tuple[Member, ...],
        target: BoolArray,
        hard: FloatArray,
        analog: AnalogDay,
    ) -> DayStages:
        if world.days[int(world.day_index[target][0])] == TOMORROW:
            raise ArithmeticError("Stage capture failed")
        return capture(world, chains, used, target, hard, analog)

    morning.monkeypatch.setattr(open_blend, "_stages", miss_tomorrow)
    rows, message = _issue_and_send(morning)

    assert rows == expected_rows
    assert message == expected_message
    assert list(
        morning.rows().filter(stages__isnull=True).values_list("target_date", flat=True)
    ) == [TOMORROW]
    [failure] = [
        record for record in pyracast_logs.messages if "method_stages_unrecorded" in record
    ]
    assert f"plant_id={morning.plant.pk}" in failure
    assert f"day={TOMORROW}" in failure
    assert "error_type=ArithmeticError" in failure
