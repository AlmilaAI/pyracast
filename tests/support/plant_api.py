from datetime import date
from typing import Any

from django.test import Client

from tests.support.domain import System, make_system, plant_today


def setup_plant(
    *, eic: str = "", production_start: date | None = None, system: System | None = None
) -> tuple[Client, str, dict[str, Any]]:
    system = system or make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/"
    response = client.post(
        base,
        {
            "name": "PV",
            "mount_card": "tracker",
            "dc_capacity_mw": 1,
            "permitted_power_mw": 1,
            "production_start": production_start or plant_today(),
            "eic": eic,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    return client, base, response.json()


def layout_codes(parameters: dict[str, Any]) -> list[str]:
    return [reason["code"] for reason in parameters["forecast_reasons"] if reason["first_day"]]
