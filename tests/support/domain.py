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
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.capacity import local_day
from pyracast.plants.models import Plant
from pyracast.plants.parameters import declaration
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region
from pyracast.regions.operations import submit_region
from pyracast.regions.zones import ISTANBUL_ZONE
from tests.support.approvals import approve_region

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
    account = create_account(
        admin,
        provider="fixture",
        external_account_id=username("customer", label),
        api_key="",
    )
    binding = seed_binding(
        admin,
        region.pk,
        provider_account_id=account.pk,
        site_id="site",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    if approved:
        validate_binding(admin, binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
        approve_region(admin, region.pk, binding.pk, NOW, verified_market_code=False)
    return System(member, admin, tenant, region, account, binding)
