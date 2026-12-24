from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.hosted_weather.models import WeatherHistorySettings
from pyracast.plants.capacity import local_day
from pyracast.plants.models import Plant
from pyracast.plants.parameters import declaration
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region, RegionStatus
from pyracast.regions.operations import submit_region
from pyracast.regions.review import set_review_status
from pyracast.regions.zones import ISTANBUL_ZONE

NOW = datetime(2026, 11, 9, 13, tzinfo=UTC)


def plant_today() -> date:
    return local_day(timezone.now(), ISTANBUL_ZONE)


def established_start() -> date:
    """A production start early enough that an outage of the last hours never precedes it."""
    return plant_today() - timedelta(days=5)


def declared_start(plant: Plant) -> date:
    record = declaration(plant)
    assert record is not None
    return record.production_start


@dataclass
class System:
    member: User
    admin: User
    tenant: Tenant
    region: Region


def labelled(text: str, label: str) -> str:
    return f"{text} {label}" if label else text


def username(name: str, label: str) -> str:
    return f"{label}-{name}" if label else name


def address(local_part: str, label: str) -> str:
    return f"{local_part}@{label}.example.test" if label else f"{local_part}@example.test"


def make_system(*, approved: bool = False, label: str = "") -> System:
    member = User.objects.create(username=username("member", label))
    admin = User.objects.create(username=username("admin", label), is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name=labelled("Tenant", label))
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        Member(member),
        tenant.pk,
        name=labelled("Site", label),
        latitude=40,
        longitude=29,
    )
    if approved:
        # Transactional tests flush the limits seeded by the weather migration.
        WeatherHistorySettings.objects.get_or_create(pk=1)
        set_review_status(region, RegionStatus.APPROVED, now=NOW)
        record_audit(
            AuditAction.REGION_APPROVED,
            actor=admin,
            region=region,
            revision=region.revision,
            details={"market_code": None},
        )
    return System(member, admin, tenant, region)
