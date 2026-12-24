from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.contrib.auth.models import User
from django.db import connection
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.connections.contracts import ProviderData
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.connections.operations import create_account
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.validation import validate_binding
from pyracast.hosted_weather.models import WeatherHistorySettings
from pyracast.plants.capacity import local_day
from pyracast.plants.models import Plant, PlantConfiguration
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


def provider_key(name: str = "TEST_KEY") -> str:
    return f"test-only-{name}"


class FakeAdapter:
    def __init__(self, action: Callable[[], None] = lambda: None) -> None:
        self.action = action

    def prepare(self, binding: SiteBinding) -> None:
        pass

    def validate(self, binding: SiteBinding) -> None:
        assert not connection.in_atomic_block
        self.action()

    def fetch(self, binding: SiteBinding, target_date: object) -> ProviderData:
        assert not connection.in_atomic_block
        self.action()
        return ProviderData({"fixture": True}, ())


@dataclass
class System:
    member: User
    admin: User
    tenant: Tenant
    region: Region


@dataclass
class ProviderSystem(System):
    account: ProviderAccount
    binding: SiteBinding


def seed_binding(
    actor: User,
    region_id: int,
    *,
    provider_account_id: int,
    site_id: str,
    capacity_kw: float,
    capacity_semantics_verified: bool = True,
    **settings: object,
) -> SiteBinding:
    region = Region.objects.get(pk=region_id)
    binding = SiteBinding.objects.create(
        region=region,
        region_revision=region.revision,
        provider_account_id=provider_account_id,
        site_id=site_id,
        capacity_kw=capacity_kw,
        capacity_semantics_verified=capacity_semantics_verified,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        **({"settings_verification_reference": "fixture-development-only"} | settings),
    )
    record_audit(
        AuditAction.BINDING_CONFIGURED,
        actor=actor,
        region=region,
        revision=region.revision,
        details={"binding_id": binding.pk},
    )
    return binding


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
            details={"binding_id": None, "market_code": None},
        )
    return System(member, admin, tenant, region)


def add_site(admin: User, region: Region, account: ProviderAccount) -> SiteBinding:
    binding = seed_binding(
        admin,
        region.pk,
        provider_account_id=account.pk,
        site_id="site",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    if region.status == RegionStatus.APPROVED:
        validate_binding(admin, binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
        region.approved_binding = binding
        region.save(update_fields=("approved_binding",))
        CollectionJob.objects.create(
            binding=binding,
            scheduled_for=NOW,
            available_at=NOW,
            target_date=local_day(NOW, region.timezone) + timedelta(days=1),
        )
    PlantConfiguration.objects.filter(region=region).update(binding=binding)
    return binding


def with_provider_site(system: System) -> ProviderSystem:
    """The plant with a provider account and site; only for tests of code that will be deleted."""
    if isinstance(system, ProviderSystem):
        return system
    region = system.region
    label = system.member.username.removesuffix("member").removesuffix("-")
    account = create_account(
        system.admin,
        provider="fixture",
        external_account_id=username("customer", label),
        api_key="",
    )
    binding = add_site(system.admin, region, account)
    return ProviderSystem(system.member, system.admin, system.tenant, region, account, binding)
