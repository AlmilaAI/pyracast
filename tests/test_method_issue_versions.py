from datetime import date, timedelta

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.db import IntegrityError, connection, transaction
from psycopg.errors import CheckViolation

from pyracast.plants.models import MethodIssue, MethodIssueOrigin
from tests.support.forecast_replay import FIRST, replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


def test_method_issue_version_table_trigger_and_append_only_immutability(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    try:
        version_model = apps.get_model("plants", "MethodIssueVersion")
    except LookupError as error:
        raise AssertionError("MethodIssueVersion model does not exist yet") from error

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)

    v1 = version_model.objects.create(
        issue=issue,
        plant=rp.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=LIVE_SLOT + timedelta(minutes=5),
        committed_at=LIVE_SLOT + timedelta(minutes=6),
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=issue.payloads,
        steps=issue.steps,
        stages=issue.stages,
    )

    # Direct SQL UPDATE on plants_methodissueversion must fail with check violation (23514).
    with (
        pytest.raises(IntegrityError) as raised,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "UPDATE plants_methodissueversion SET version_number = 2 WHERE id = %s",
            [v1.pk],
        )
    assert isinstance(raised.value.__cause__, CheckViolation)

    # INSERT pointing at a non-live (shadow) issue must fail with check violation (23514).
    shadow = MethodIssue.objects.create(
        plant=rp.plant,
        capacity=issue.capacity,
        configuration=issue.configuration,
        facts=issue.facts,
        version=issue.version,
        slot_at=issue.slot_at + timedelta(hours=4),
        reference_at=issue.reference_at,
        target_date=issue.target_date,
        cutoff_at=issue.cutoff_at,
        issued_at=issue.issued_at + timedelta(hours=4),
        mode=issue.mode,
        origin=MethodIssueOrigin.SHADOW,
        status=issue.status,
        payloads=issue.payloads,
        outage_scenarios=issue.outage_scenarios,
        steps=issue.steps,
        stages=issue.stages,
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
    )
    with pytest.raises(IntegrityError) as shadow_raised, transaction.atomic():
        version_model.objects.create(
            issue=shadow,
            plant=rp.plant,
            capacity=shadow.capacity,
            version_number=1,
            call_fingerprint="c" * 64,
            day_fingerprint="d" * 64,
            incident_revision_ids=[],
            reason="outage_record",
            calculated_at=LIVE_SLOT + timedelta(minutes=5),
            committed_at=LIVE_SLOT + timedelta(minutes=6),
            inputs=shadow.inputs,
            diagnostics=shadow.diagnostics,
            payloads=shadow.payloads,
            steps=shadow.steps,
            stages=shadow.stages,
        )
    assert isinstance(shadow_raised.value.__cause__, CheckViolation)
# Run once beside this change.
