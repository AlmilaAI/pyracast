from datetime import datetime

from django.db.models import Q
from django.db.models.functions import Coalesce

from pyracast.metering.plant_code_models import LookupOutcome, PlantCodeProposal
from pyracast.plants.models import active_plant


def lookup_candidate(now: datetime) -> tuple[datetime, int] | None:
    automatic = Q(
        verification__isnull=True,
        manual_only=False,
        outcome=LookupOutcome.PENDING,
        available_at__lte=now,
    ) & (Q(lease_token__isnull=True) | Q(lease_expires_at__lte=now))
    manual = Q(verification__available_at__lte=now) & (
        Q(verification__lease_token__isnull=True) | Q(verification__lease_expires_at__lte=now)
    )
    return (
        PlantCodeProposal.objects.open()
        .filter(automatic | manual, active_plant("plant__"))
        .annotate(due_at=Coalesce("verification__available_at", "available_at"))
        .order_by("due_at", "pk")
        .values_list("due_at", "pk")
        .first()
    )
