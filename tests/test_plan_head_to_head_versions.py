from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.apps import apps

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import MeasurementBasis
from pyracast.plants.plan_source import day_ahead_decision_cutoff
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_plan_head_to_head_excludes_stopped_hours_and_gates_on_version_commit_cutoff(
    series_reads: SeriesReads,
) -> None:
    try:
        version_model = apps.get_model("plants", "MethodIssueVersion")
    except LookupError as error:
        raise AssertionError("MethodIssueVersion model does not exist yet") from error

    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    cutoff = day_ahead_decision_cutoff(day)
    read.meter(-1, energy_mwh=20)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={h: Decimal("25") for h in range(7, 17)})

    # Issue made well before cutoff, with a 2-hour recorded full stop (10:00-12:00).
    issue = read.issue(-1, issued_at=cutoff - timedelta(hours=4), power_mw=30)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Stop",
        notes="",
        starts_at=start + 10 * HOUR,
        ends_at=start + 12 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )

    # 1. Before any late version: issue committed before cutoff -> head-to-head on scored hours.
    [compared] = read.compare(-1, -1, plan_mode="automatic")
    plan = compared["plan_comparison"]
    assert plan is not None
    assert plan["forecast_slot_at"] is not None
    assert plan["plan_error_mwh"] is None
    stopped_plan = [
        h
        for h in plan["hours"]
        if datetime.fromisoformat(h["start"]) >= start + 10 * HOUR
        and datetime.fromisoformat(h["end"]) <= start + 12 * HOUR
    ]
    assert len(stopped_plan) == 2
    for h in stopped_plan:
        assert h["scored"] is False
        assert h["plan_error_mwh"] is None
        assert h["forecast_error_mwh"] is None
        assert h["closer"] is None

    # 2. Version committed AFTER the D-1 cutoff -> plan column kept, no head-to-head verdict.
    version_model.objects.create(
        issue=issue,
        plant=read.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=cutoff + timedelta(hours=2),
        committed_at=cutoff + timedelta(hours=2, minutes=1),
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=issue.payloads,
        steps=issue.steps,
        stages=issue.stages,
    )
    [after_late_version] = read.compare(-1, -1, plan_mode="automatic")
    late_plan = after_late_version["plan_comparison"]
    assert late_plan is not None
    assert late_plan["forecast_slot_at"] is None
    assert late_plan["hourly_verdict"] is None
    assert late_plan["daily_verdict"] is None
