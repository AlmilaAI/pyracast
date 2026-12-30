"""Whether a plant's own settled months speak against learning in settled terms."""

from datetime import datetime

from .models import SettledTermsMonth
from .provisional_clock import previous

# A share of the energy settled in two months.
WORSE_BY = 0.003


def switched_off(plant_id: int, known_at: datetime) -> bool:
    """After its last two settled months together were worse for it, until two are not."""
    newest = SettledTermsMonth.objects.filter(
        plant_id=plant_id, finished_at__lte=known_at
    ).order_by("-month")[:2]
    months = list(newest)
    if len(months) < 2 or months[1].month != previous(months[0].month):
        return False
    energy = sum(month.energy_mwh for month in months)
    return sum(month.added_miss_mwh for month in months) > WORSE_BY * energy
