from datetime import date
from urllib.parse import urlencode

from django.conf import settings

from pyracast.regions.models import Region


def workspace_url(tenant_id: int, path: str = "") -> str:
    """Links in mail start at the configured public origin, never at a request's host."""
    return f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/w/{tenant_id}/{path}"


def plant_url(region: Region) -> str:
    return workspace_url(region.tenant_id, f"plants/{region.pk}/forecast/")


def approval_plant_url(region: Region) -> str:
    return f"{plant_url(region)}?from=approval"


def outages_url(region: Region) -> str:
    return workspace_url(region.tenant_id, f"plants/{region.pk}/outages/")


def production_upload_url(region: Region) -> str:
    return workspace_url(region.tenant_id, f"plants/{region.pk}/production/#production-import")


def stop_hours_url(outages_address: str, day: date) -> str:
    return f"{outages_address}#stop-hours-{day.isoformat()}"


def production_url(region: Region) -> str:
    return workspace_url(region.tenant_id, f"plants/{region.pk}/production/")


def technical_details_url(region: Region) -> str:
    return workspace_url(region.tenant_id, f"plants/{region.pk}/settings/?view=configuration")


def plant_code_url(region: Region) -> str:
    return f"{technical_details_url(region)}#plant-code"


def reminders_url(region: Region) -> str:
    return workspace_url(region.tenant_id, f"plants/{region.pk}/settings/?view=reminders")


def forecast_day_url(plant_address: str, day: date) -> str:
    query = {"date": day.isoformat()}
    return f"{plant_address}?{urlencode(query)}"
