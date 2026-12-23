from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import MethodIssue
from tests.support.invariants import stored_again


def pinned(row: MethodIssue, *records: PlantIncident) -> MethodIssue:
    ids = [record.revisions.get(revision=record.revision).pk for record in records]
    partial = partial_outages(pinned_incidents(row.plant_id, ids))
    assert row.configuration
    facts = dated_facts_in_service(
        capacity_rows(row.capacity),
        partial,
        row.configuration.timezone,
        row.configuration.measurement_basis,
    )
    return stored_again(
        row,
        inputs={
            "site": {"timezone": row.configuration.timezone},
            "incident_revision_ids": ids,
            "facts_sha256": facts_digest(facts),
        },
    )
