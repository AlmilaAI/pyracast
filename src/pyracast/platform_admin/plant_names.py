from django.db.models import OuterRef, Subquery
from django.db.models.functions import Coalesce

from pyracast.plants.models import Plant


def first_plant_name(region: str, fallback: str) -> Coalesce:
    return Coalesce(
        Subquery(
            Plant.objects.filter(region_id=OuterRef(region)).order_by("pk").values("name")[:1]
        ),
        fallback,
    )
