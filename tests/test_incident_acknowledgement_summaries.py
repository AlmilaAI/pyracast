from datetime import UTC, datetime
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db.models import QuerySet

from pyracast.incidents.acknowledgements import (
    AcknowledgementStatus,
    OutageAcknowledgementSummary,
    acknowledgement_status_for,
    outage_acknowledgement_summaries,
)
from pyracast.incidents.api import IncidentListOutput, IncidentOutput, StillOpenOutput
from pyracast.incidents.models import (
    IncidentAcknowledgement,
    IncidentKind,
    IncidentRevision,
    OutageEffect,
    PlantIncident,
)


def _incident(pk: int, revision: int) -> PlantIncident:
    now = datetime(2027, 1, 5, 7, 20, tzinfo=UTC)
    return PlantIncident(
        id=pk,
        plant_id=1,
        declared_configuration_id=1,
        revision=revision,
        kind=IncidentKind.INVERTER,
        title=f"Outage {pk}",
        notes="",
        starts_at=datetime(2027, 1, 5, 7, 0, tzinfo=UTC),
        ends_at=None,
        planned=False,
        ended_from_production=False,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
        grid_limit_mw=None,
        created_at=now,
        updated_at=now,
    )


def _ack(
    incident: PlantIncident,
    rev: int,
    *,
    first_name: str,
    last_name: str,
    actor_id: int | None = 1,
    acknowledged_by_id: int = 2,
) -> IncidentAcknowledgement:
    actor = User(
        id=acknowledged_by_id,
        username=f"user-{incident.pk}-{rev}",
        first_name=first_name,
        last_name=last_name,
    )
    revision = IncidentRevision(incident=incident, revision=rev, actor_id=actor_id)
    ack = IncidentAcknowledgement(
        revision=revision,
        acknowledged_by=actor,
        acknowledged_by_id=acknowledged_by_id,
        acknowledged_at=datetime(2027, 1, 5, 7, 24, tzinfo=UTC),
    )
    return ack


def test_empty_incidents_return_no_summaries_without_querying_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_filter(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("empty incidents must not build a query")

    monkeypatch.setattr(IncidentAcknowledgement.objects, "filter", fail_filter)
    assert outage_acknowledgement_summaries([]) == []


def test_summary_query_bounds_each_row_by_its_own_revision_before_distinct_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_sql: list[str] = []
    original_distinct = QuerySet.distinct

    def capture_distinct(self: QuerySet[Any], *field_names: Any) -> Any:
        final_qs = original_distinct(self, *field_names)
        if final_qs.model is IncidentAcknowledgement:
            captured_sql.append(str(final_qs.query))
            return []
        return final_qs

    monkeypatch.setattr(QuerySet, "distinct", capture_distinct)

    rows = [_incident(11, 2), _incident(12, 1), _incident(13, 2)]
    summaries = outage_acknowledgement_summaries(rows)

    assert len(summaries) == 3
    assert len(captured_sql) == 1
    sql = captured_sql[0]
    assert "DISTINCT ON" in sql
    assert "snapshot" not in sql
    # Each revision group binds its own incident IDs to its own <= revision ceiling in WHERE.
    assert (
        '("incidents_incidentrevision"."incident_id" IN (11, 13) '
        'AND "incidents_incidentrevision"."revision" <= 2)'
    ) in sql
    assert (
        '("incidents_incidentrevision"."incident_id" IN (12) '
        'AND "incidents_incidentrevision"."revision" <= 1)'
    ) in sql


def test_incident_list_serializer_exposes_only_current_revision_receipt() -> None:
    pending_row = _incident(1, 1)
    stale_row = _incident(2, 2)
    acked_row = _incident(3, 2)

    stale_status, stale_ack, stale_rev = acknowledgement_status_for(
        stale_row, _ack(stale_row, 1, first_name="Old", last_name="Actor")
    )
    acked_status, acked_ack, acked_rev = acknowledgement_status_for(
        acked_row, _ack(acked_row, 2, first_name="Deniz", last_name="Kaya")
    )
    summaries = {
        pending_row.pk: OutageAcknowledgementSummary(
            pending_row, AcknowledgementStatus.PENDING, None, None
        ),
        stale_row.pk: OutageAcknowledgementSummary(stale_row, stale_status, stale_ack, stale_rev),
        acked_row.pk: OutageAcknowledgementSummary(acked_row, acked_status, acked_ack, acked_rev),
    }
    context = {
        "pending": {},
        "open_loss_states": {},
        "plant_timezone": "Europe/Istanbul",
        "acknowledgements": summaries,
        "price_calls": {},
    }

    pending_data = IncidentListOutput(pending_row, context=context).data
    assert pending_data["acknowledgement_status"] == "pending"
    assert pending_data["acknowledgement"] is None

    stale_data = IncidentListOutput(stale_row, context=context).data
    assert stale_data["acknowledgement_status"] == "stale"
    assert stale_data["acknowledgement"] is None
    assert "Old" not in str(stale_data)

    acked_data = IncidentListOutput(acked_row, context=context).data
    assert acked_data["acknowledgement_status"] == "acknowledged"
    assert acked_data["acknowledgement"] == {
        "revision_acknowledged": 2,
        "acknowledged_by": {"name": "Deniz Kaya"},
        "acknowledged_at": "2027-01-05T07:24:00Z",
        "is_revision_author": False,
    }

    author_row = _incident(4, 1)
    author_status, author_ack, author_rev = acknowledgement_status_for(
        author_row,
        _ack(author_row, 1, first_name="Deniz", last_name="Kaya", actor_id=7, acknowledged_by_id=7),
    )
    system_row = _incident(5, 1)
    system_status, system_ack, system_rev = acknowledgement_status_for(
        system_row,
        _ack(
            system_row,
            1,
            first_name="Deniz",
            last_name="Kaya",
            actor_id=None,
            acknowledged_by_id=7,
        ),
    )
    extra_context = {
        **context,
        "acknowledgements": {
            author_row.pk: OutageAcknowledgementSummary(
                author_row, author_status, author_ack, author_rev
            ),
            system_row.pk: OutageAcknowledgementSummary(
                system_row, system_status, system_ack, system_rev
            ),
        },
    }
    assert IncidentListOutput(author_row, context=extra_context).data["acknowledgement"] == {
        "revision_acknowledged": 1,
        "acknowledged_by": {"name": "Deniz Kaya"},
        "acknowledged_at": "2027-01-05T07:24:00Z",
        "is_revision_author": True,
    }
    assert IncidentListOutput(system_row, context=extra_context).data["acknowledgement"] == {
        "revision_acknowledged": 1,
        "acknowledged_by": {"name": "Deniz Kaya"},
        "acknowledged_at": "2027-01-05T07:24:00Z",
        "is_revision_author": False,
    }

    still_open_data = StillOpenOutput(acked_row, context=context).data
    assert still_open_data["acknowledgement_status"] == "acknowledged"
    assert still_open_data["acknowledgement"] == acked_data["acknowledgement"]

    plain_output = IncidentOutput(acked_row).data
    assert "acknowledgement_status" not in plain_output
    assert "acknowledgement" not in plain_output
