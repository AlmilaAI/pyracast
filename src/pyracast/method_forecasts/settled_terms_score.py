"""Whether a plant's own settled months speak against learning in settled terms."""

from datetime import datetime

from .models import SettledTermsMonth

# A share of the energy settled in two months.
WORSE_BY = 0.003


def switched_off(plant_id: int, known_at: datetime) -> bool:
    """After its last two months together were worse for it, until two are not. A month without
    a comparison is no verdict."""
    months = SettledTermsMonth.objects.filter(
        plant_id=plant_id, finished_at__lte=known_at, energy_mwh__gt=0
    ).order_by("-month")[:2]
    if len(months) < 2:
        return False
    energy = sum(month.energy_mwh for month in months)
    return sum(month.added_miss_mwh for month in months) > WORSE_BY * energy
