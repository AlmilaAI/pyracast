from pyracast.incidents.evidence import (
    IncidentEvidence as IncidentEvidence,
)


def excludes_meter_hours(row: IncidentEvidence) -> bool:
    # A stop says nothing about the healthy plant; a partial outage stays and scales the panels.
    return row.stops_plant and row.cancelled_at is None


def hides_detection_hours(row: IncidentEvidence) -> bool:
    # No expected energy can be stated for a stop or an unknown effect; a partial outage scales it.
    return (row.stops_plant or row.effect_unknown) and row.cancelled_at is None


def impact_unknown(row: IncidentEvidence) -> bool:
    return row.effect_unknown
