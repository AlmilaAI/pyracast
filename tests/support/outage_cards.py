from datetime import datetime
from typing import Any

from django.utils import timezone

from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence
from pyracast.plants.models import Plant


def outage_card(
    plant: Plant, *support: tuple[datetime, datetime], **values: Any
) -> OutageCandidate:
    """An open card for a full stop, proven in the hours of `support` and without an end."""
    starts_at, observed_through = support[0][0], support[-1][1]
    card = OutageCandidate.objects.create(
        plant=plant,
        **{
            "kind": "full_stop",
            "status": "ongoing",
            "priority": "red",
            "starts_at": starts_at,
            "observed_through": observed_through,
            "actual_mwh": 0,
            "expected_mwh": 10,
            "severity": 1,
            "evidence": {},
            "evidence_start": starts_at,
            "evidence_end": observed_through,
            "evaluated_at": timezone.now(),
            "algorithm_version": "stops-1",
            "tracked_from": starts_at,
            "tracked_through": observed_through,
        }
        | values,
    )
    OutageCandidateEvidence.objects.create(
        candidate=card,
        revision=card.revision,
        support=[[start.isoformat(), end.isoformat()] for start, end in support],
    )
    return card
