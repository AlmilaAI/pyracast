from allauth.account.models import EmailAddress
from django.contrib.auth.models import User

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.regions.models import RegionStatus
from pyracast.regions.operations import submit_region
from pyracast.regions.review import set_review_status
from tests.support.domain import NOW, System
from tests.support.notifications import member_set


def member(system: System, email: str, *, verified: bool = True, active: bool = True) -> User:
    user = User.objects.create(username=email, email=email, is_active=active)
    Membership.objects.create(tenant=system.tenant, user=user)
    EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
    return user


def group(system: System, addresses: list[str] | None = None) -> ReminderSchedule:
    return configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        enabled=True,
        recipients=addresses or [],
        include_workspace_members=True,
        language="en",
        now=NOW,
    )


def second_workspace(system: System, name: str = "Second") -> System:
    """An approved plant of another workspace."""
    administrator = User.objects.create(username=f"{name}-admin", email=f"{name}@example.com")
    tenant = Tenant.objects.create(name=name)
    Membership.objects.create(user=administrator, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        Member(administrator),
        tenant.pk,
        name=name,
        latitude=41,
        longitude=30,
    )
    set_review_status(region, RegionStatus.APPROVED, now=NOW)
    region.refresh_from_db()
    return System(administrator, system.admin, tenant, region)
