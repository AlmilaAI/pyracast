from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.plants.filed_plan import Declaration, FiledHour, record_filed_plan
from pyracast.plants.models import FiledPlanConfirmation, Plant

DAY = date(2026, 11, 8)
HOUR = timedelta(hours=1)


def signed_in(person: User) -> Client:
    client = Client()
    client.force_login(person)
    return client


def filed_url(plant: Plant) -> str:
    return (
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}/plants/"
        f"{plant.pk}/filed-plan/"
    )


def declaration(
    energy: str = "1.234567",
    revision: int | None = None,
    *,
    day: date = DAY,
    offset: int = 3,
    count: int = 24,
) -> dict[str, Any]:
    first = datetime.combine(day, datetime.min.time(), UTC) - offset * HOUR
    return {
        "target_date": day.isoformat(),
        "expected_revision": revision,
        "action": "entered_values",
        "hours": [
            {"starts_at": (first + i * HOUR).isoformat(), "energy_mwh": energy}
            for i in range(count)
        ],
    }


def record_for(
    plant: Plant, person: User, *, revision: int = 0, day: date = DAY
) -> FiledPlanConfirmation:
    first = datetime.combine(day, datetime.min.time(), UTC) - 3 * HOUR
    result = record_filed_plan(
        Member(person),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        target_date=day,
        expected_revision=revision,
        declaration=Declaration(
            tuple(FiledHour(first + i * HOUR, Decimal(revision + 1)) for i in range(24)), None, None
        ),
    )
    assert result.latest is not None
    return result.latest
