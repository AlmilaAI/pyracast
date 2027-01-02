import re
from collections.abc import Callable
from datetime import datetime, time, timedelta
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.test import Client
from django.utils import timezone

from pyracast import trash
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.event_mail import reachable_members
from pyracast.accounts.feed_tokens import mint_feed_token
from pyracast.accounts.invitations import (
    accept_workspace_invitation,
    compose_invitation,
    invite_workspace_member,
)
from pyracast.accounts.models import (
    Membership,
    PortfolioFeedToken,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
    WorkspaceTrialRoles,
)
from pyracast.accounts.operations import reassign_workspace_admin, set_workspace_designation
from pyracast.accounts.trial_roles import TrialRolesChange, change_workspace_trial_roles
from pyracast.background.failures import ItemsFailedError
from pyracast.deletion_record import Counted, Deleted, deletion_of, deletion_records
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.outreach.call_records import CallRecordChange, change_workspace_call_record
from pyracast.outreach.models import Offer, OfferState, WorkspaceCallRecord
from pyracast.outreach.offer_operations import OfferAnswer
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.platform_admin.tenants import WorkspaceRenameForm
from pyracast.purge_warning import warn_before_purge
from pyracast.regions.models import RETENTION, AuditEvent, Region, purge_due_of
from pyracast.trash import postpone_purges, purge_expired, purge_now, restore_region, trash_region
from pyracast.workspace_deletion import (
    delete_workspace,
    purge_bin,
    purge_workspace_now,
    restore_workspace,
)
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System
from tests.support.errors import raises_code
from tests.support.offers import answer, sent_offer
from tests.support.plant_operations import make_plant
from tests.support.support_visits import open_path, support_headers
from tests.support.trash_operations import revised_observation, sibling_plant
from tests.support.workspace_screens import client_for

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
DAY = timedelta(days=1)


class Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.at = NOW
        monkeypatch.setattr(timezone, "now", lambda: self.at)


def operator_of(system: System) -> Platform:
    return Platform(system.admin)


def deleted_at(model: type[Region | Tenant], pk: int) -> datetime | None:
    return model.objects.values_list("deleted_at", flat=True).get(pk=pk)


def purge_all(now: datetime) -> None:
    for _cycle in range(2):
        purge_bin(now)


def invited(system: System) -> tuple[User, str]:
    """Someone with a sent invitation, and the token in its mail."""
    user = User.objects.create(username="invited", email="invited@example.test")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    invitation = invite_workspace_member(Member(system.member), system.tenant.pk, user.email)
    with transaction.atomic():
        message = compose_invitation(invitation.pk, "en", timezone.now())
    assert isinstance(message, EmailMultiAlternatives)
    link = re.search(r"#token=([\w-]+)", str(message.body))
    assert link is not None
    return user, link[1]


def test_a_workspace_comes_back_whole_in_one_act(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    second, earlier = sibling_plant(system), sibling_plant(system)
    clock = Clock(monkeypatch)
    trash_region(Member(system.member), system.tenant.pk, earlier.region_id)
    clock.at = NOW + 2 * DAY

    deleted = delete_workspace(operator_of(system), system.tenant.pk, asked_by="Phone, the owner")

    assert deleted
    together = {plant.region_id, second.region_id}
    assert {deleted_at(Region, pk) for pk in together} == {clock.at}
    assert deleted_at(Tenant, system.tenant.pk) == clock.at
    assert deleted_at(Region, earlier.region_id) == NOW

    clock.at = NOW + 20 * DAY
    restored = restore_workspace(operator_of(system), system.tenant.pk)

    assert restored
    assert {deleted_at(Region, pk) for pk in together} == {None}
    assert deleted_at(Tenant, system.tenant.pk) is None
    assert deleted_at(Region, earlier.region_id) == NOW
    restore_region(Member(system.member), system.tenant.pk, earlier.region_id)


def test_a_second_press_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _plant = make_plant(monkeypatch)
    clock = Clock(monkeypatch)
    delete = partial(delete_workspace, operator_of(system), system.tenant.pk)

    pressed = behind_open_transaction(delete, delete, expect_waiter="blocks")
    clock.at = NOW + DAY
    pressed_later = delete()
    assert (pressed, pressed_later) == ((True, False), False)
    assert deleted_at(Tenant, system.tenant.pk) == NOW

    restore = partial(restore_workspace, operator_of(system), system.tenant.pk)
    pressed = behind_open_transaction(restore, restore, expect_waiter="blocks")
    assert pressed == (True, False)


def test_members_lose_a_deleted_workspace_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    User.objects.filter(pk=system.member.pk).update(email="member@example.test")
    EmailAddress.objects.create(
        user=system.member, email="member@example.test", verified=True, primary=True
    )
    client = client_for(system.member)
    base = f"/api/tenants/{system.tenant.pk}/"
    path = f"{base}members/"
    _token, secret = mint_feed_token(Member(system.member), system.tenant.pk, label="Excel")
    feed = f"/api/feeds/{system.tenant.pk}/portfolio.csv"
    bearer: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {secret}"}

    def workspaces() -> list[int]:
        found = client.get("/api/tenants/").json()
        return [row["id"] for row in (found["results"] if isinstance(found, dict) else found)]

    assert workspaces() == [system.tenant.pk]
    assert client.get(path).status_code == 200
    assert Client().get(feed, **bearer).status_code != 401

    delete_workspace(operator_of(system), system.tenant.pk)

    assert workspaces() == []
    assert client.get(path).status_code in {403, 404}
    assert client.get(f"{base}trash/regions/").status_code in {403, 404}
    assert Client().get(feed, **bearer).status_code == 401
    assert not reachable_members(system.tenant.pk).exists()
    with pytest.raises(ForbiddenError):
        restore_region(Member(system.member), system.tenant.pk, plant.region_id)
    with raises_code(ErrorCode.CONFLICT):
        restore_region(operator_of(system), system.tenant.pk, plant.region_id)

    restore_workspace(operator_of(system), system.tenant.pk)

    assert workspaces() == [system.tenant.pk]
    assert client.get(path).status_code == 200
    assert reachable_members(system.tenant.pk).exists()
    assert Client().get(feed, **bearer).status_code == 401


def test_a_support_visit_ends_with_the_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _plant = make_plant(monkeypatch)
    client, visitor = verified_admin()
    visits = SupportVisit.objects.filter(user=visitor, tenant_id=system.tenant.pk)

    def enter() -> int:
        return client.post(open_path(system.tenant), {"reason": "Checks a report"}).status_code

    # Opened at the same moment, after the deletion ended the visits it saw.
    entered, _deleted = behind_open_transaction(
        enter,
        lambda: delete_workspace(operator_of(system), system.tenant.pk),
        expect_waiter="blocks",
    )
    visit = visits.get()
    seen = support_headers(client, visit)
    members = f"/api/tenants/{system.tenant.pk}/members/"

    def reached() -> tuple[int, int, object]:
        listed = client.get("/api/tenants/", headers=seen).json()["results"]
        session = client.get("/api/session/").json()["support"]
        return len(listed), client.get(members, headers=seen).status_code, session

    assert entered == 303
    assert reached() == (0, 403, None)
    assert enter() == 404

    restore_workspace(operator_of(system), system.tenant.pk)

    assert reached() == (0, 403, None)
    assert not visits.filter(closed_at__isnull=True).exists()
    assert enter() == 303
    # Another press of a page that is out of date.
    restore_workspace(operator_of(system), system.tenant.pk)
    assert visits.filter(closed_at__isnull=True).count() == 1


def test_a_visit_nobody_used_since_the_deletion_ends_with_the_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _plant = make_plant(monkeypatch)
    client, visitor = verified_admin()
    behind_open_transaction(
        lambda: client.post(open_path(system.tenant), {"reason": "Checks a report"}),
        lambda: delete_workspace(operator_of(system), system.tenant.pk),
        expect_waiter="blocks",
    )

    restore_workspace(operator_of(system), system.tenant.pk)

    visit = SupportVisit.objects.get(user=visitor)
    assert visit.closed_at is not None
    listed = client.get("/api/tenants/", headers=support_headers(client, visit)).json()
    assert listed["results"] == []


@pytest.mark.parametrize("change", ["name", "type", "administrator", "roles", "calls"])
def test_no_change_slips_past_the_deletion(monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    system, _plant = make_plant(monkeypatch)
    tenant = system.tenant
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(user=viewer, tenant=tenant, role=WorkspaceRole.VIEWER)
    operator = operator_of(system)
    rename = WorkspaceRenameForm(
        {"name": "Another name", "expected_name": tenant.name},
        instance=Tenant.objects.get(pk=tenant.pk),
    )
    assert rename.is_valid()
    changes: dict[str, Callable[[], object]] = {
        "name": lambda: rename.apply(system.admin),
        "type": lambda: set_workspace_designation(
            operator, tenant.pk, is_internal=True, expected_revision=1
        ),
        "administrator": lambda: reassign_workspace_admin(
            system.admin, tenant.pk, viewer.pk, expected_admin_id=system.member.pk
        ),
        "roles": lambda: change_workspace_trial_roles(
            operator, tenant.pk, change=TrialRolesChange(kgup_filer_label="Us"), expected_revision=0
        ),
        "calls": lambda: change_workspace_call_record(
            operator, tenant.pk, change=CallRecordChange(do_not_call=True), expected_revision=0
        ),
    }

    def refused() -> bool:
        try:
            changes[change]()
        except DomainError:
            return True
        return False

    outcome = behind_open_transaction(
        lambda: delete_workspace(operator, tenant.pk), refused, expect_waiter="blocks"
    )

    assert outcome == (True, True)
    restore_workspace(operator, tenant.pk)
    assert Tenant.objects.values_list("name", "is_internal").get(pk=tenant.pk) == (
        tenant.name,
        False,
    )
    assert Membership.objects.get(user=viewer).role == WorkspaceRole.VIEWER
    assert not WorkspaceTrialRoles.objects.exists()
    assert not WorkspaceCallRecord.objects.exists()


def test_an_invitation_does_not_open_a_deleted_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _plant = make_plant(monkeypatch)
    user, token = invited(system)

    def accept() -> ErrorCode | None:
        try:
            accept_workspace_invitation(user, token)
        except DomainError as error:
            return ErrorCode(error.code)
        return None

    _deleted, refused = behind_open_transaction(
        lambda: delete_workspace(operator_of(system), system.tenant.pk),
        accept,
        expect_waiter="blocks",
    )
    assert refused is not None
    restore_workspace(operator_of(system), system.tenant.pk)
    assert accept() is not None
    assert not Membership.objects.filter(user=user).exists()
    assert WorkspaceInvitation.objects.filter(revoked_at__isnull=False).count() == 1


def test_no_feed_token_slips_past_the_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _plant = make_plant(monkeypatch)

    def mint() -> bool:
        try:
            mint_feed_token(Member(system.member), system.tenant.pk, label="Excel")
        except ForbiddenError:
            return False
        return True

    delete = partial(delete_workspace, operator_of(system), system.tenant.pk)
    outcome = behind_open_transaction(delete, mint, expect_waiter="blocks")
    assert outcome == (True, False)
    assert not PortfolioFeedToken.objects.filter(revoked_at__isnull=True).exists()


@pytest.mark.parametrize("typed", [False, True], ids=["registered", "typed"])
@pytest.mark.parametrize("act", ["workspace", "plant", "final"])
def test_a_running_offer_refuses_our_deletion(
    monkeypatch: pytest.MonkeyPatch, act: str, *, typed: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    offer = sent_offer(plant, system.admin, NOW - 40 * DAY, state=OfferState.ACCEPTED, typed=typed)
    acts: dict[str, Callable[[], object]] = {
        "workspace": lambda: delete_workspace(operator_of(system), system.tenant.pk),
        "plant": lambda: trash_region(operator_of(system), system.tenant.pk, plant.region_id),
        "final": lambda: purge_now(
            operator_of(system), plant.region_id, asked_by="The owner", seen=NOW
        ),
    }
    if act == "final":
        # The firm may always leave its own plant.
        trash_region(Member(system.member), system.tenant.pk, plant.region_id)

    with pytest.raises(ConflictError) as refused:
        acts[act]()

    assert offer.number in str(refused.value.message)
    assert deleted_at(Tenant, system.tenant.pk) is None
    assert Region.objects.get(pk=plant.region_id).purge_started_at is None


@pytest.mark.parametrize("typed", [False, True], ids=["registered", "typed"])
@pytest.mark.parametrize("kind", ["workspace", "plant"])
def test_an_offer_accepted_in_the_bin_keeps_what_it_covers(
    monkeypatch: pytest.MonkeyPatch, kind: str, *, typed: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    offer = sent_offer(plant, system.admin, NOW - 5 * DAY, typed=typed)
    clock = Clock(monkeypatch)
    if kind == "workspace":
        delete_workspace(operator_of(system), system.tenant.pk)
    else:
        trash_region(operator_of(system), system.tenant.pk, plant.region_id)
    answer(system.admin, offer.mail, OfferAnswer.ACCEPTED, NOW.date())
    last_day = Offer.objects.get(pk=offer.pk).covered_until
    system.member.email = "member@example.test"
    system.member.save(update_fields=("email",))
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, verified=True, primary=True
    )

    def warned() -> int:
        return warn_before_purge(clock.at)

    clock.at = NOW + RETENTION - DAY
    first_warning = warned()
    clock.at = NOW + RETENTION
    purge_all(clock.at)

    region = Region.objects.get(pk=plant.region_id)
    assert region.purge_started_at is None
    until = purge_due_of(region)
    assert until.astimezone(ZoneInfo("Europe/Istanbul")) == datetime.combine(
        last_day + DAY, time.min, ZoneInfo("Europe/Istanbul")
    )
    if kind == "workspace":
        assert purge_due_of(Tenant.objects.get(pk=system.tenant.pk)) == until
    clock.at = until - DAY
    purge_all(clock.at)
    assert Region.objects.filter(pk=plant.region_id).exists()
    # The members of a deleted workspace hear nothing; those of a plant in the bin, each time.
    assert (first_warning, warned()) == ((0, 0) if kind == "workspace" else (1, 1))
    clock.at = until
    purge_all(clock.at)
    assert not Region.objects.filter(pk=plant.region_id).exists()
    assert Tenant.objects.filter(pk=system.tenant.pk).exists() == (kind == "plant")


def test_a_firm_that_deleted_its_own_plant_is_not_held_by_an_offer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    sent_offer(plant, system.admin, NOW - 40 * DAY, state=OfferState.ACCEPTED)
    clock = Clock(monkeypatch)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)

    clock.at = NOW + RETENTION
    purge_all(clock.at)

    assert not Region.objects.filter(pk=plant.region_id).exists()


def test_a_restore_at_the_last_moment_wins_over_the_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    delete_workspace(operator_of(system), system.tenant.pk)

    behind_open_transaction(
        lambda: restore_workspace(operator_of(system), system.tenant.pk),
        lambda: purge_bin(NOW + RETENTION),
        expect_waiter="blocks",
    )

    assert deleted_at(Tenant, system.tenant.pk) is None
    assert Region.objects.get(pk=plant.region_id).purge_started_at is None
    assert not deletion_records().exists()


def test_two_operators_restore_a_workspace_once(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    _client, second = verified_admin()
    delete_workspace(operator_of(system), system.tenant.pk)

    outcome = behind_open_transaction(
        lambda: restore_workspace(operator_of(system), system.tenant.pk),
        lambda: restore_workspace(Platform(second), system.tenant.pk),
        expect_waiter="blocks",
    )

    assert outcome == (True, False)
    assert deleted_at(Region, plant.region_id) is None
    restored = AuditEvent.objects.filter(region=plant.region_id, action="region_restored")
    assert restored.count() == 1


def test_plants_leave_only_with_their_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    earlier = sibling_plant(system)
    clock = Clock(monkeypatch)
    trash_region(Member(system.member), system.tenant.pk, earlier.region_id)
    clock.at = NOW + DAY
    delete_workspace(operator_of(system), system.tenant.pk)

    # The workspace's own turn failed in this cycle, or has not come yet.
    clock.at = NOW + DAY + RETENTION
    purged = purge_expired(clock.at)

    assert purged == {"regions": 1, "plants": 1}
    assert list(Region.objects.filter(tenant=system.tenant)) == [plant.region]
    with transaction.atomic():
        postpone_purges(clock.at)
    restored = restore_workspace(operator_of(system), system.tenant.pk)
    assert restored
    assert deleted_at(Region, plant.region_id) is None


def test_a_workspace_leaves_for_good_and_its_record_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    revised_observation(system, plant, 2)
    second = sibling_plant(system)
    other, twin = make_plant(monkeypatch, label="other")
    Plant.objects.filter(pk=twin.pk).update(name=plant.name)
    revised_observation(other, twin, 2)
    kept = ProductionObservation.objects.filter(plant=twin).count()
    offer = sent_offer(plant, system.admin, NOW - 600 * DAY, state=OfferState.ACCEPTED)
    clock = Clock(monkeypatch)
    tenant_id, name = system.tenant.pk, system.tenant.name
    delete_workspace(operator_of(system), tenant_id, asked_by="Phone, the owner")

    clock.at = NOW + RETENTION - timedelta(minutes=1)
    purge_all(clock.at)
    assert Region.objects.filter(tenant_id=tenant_id).count() == 2

    clock.at = NOW + RETENTION
    with raises_code(ErrorCode.TRASH_RETENTION_EXPIRED):
        restore_workspace(operator_of(system), tenant_id)
    purge_all(clock.at)
    purge_all(clock.at)

    assert not Tenant.objects.filter(pk=tenant_id).exists()
    assert not Plant.objects.filter(pk__in=(plant.pk, second.pk)).exists()
    assert not Membership.objects.filter(user=system.member).exists()
    assert Offer.objects.filter(pk=offer.pk).exists()
    assert deleted_at(Region, twin.region_id) is None
    assert ProductionObservation.objects.filter(plant=twin).count() == kept

    records = [(entry.user, deletion_of(entry)) for entry in deletion_records()]
    assert {(row.kind, row.object_id) for _user, row in records} == {
        (Deleted.WORKSPACE, tenant_id),
        (Deleted.PLANT, plant.pk),
        (Deleted.PLANT, second.pk),
    }
    assert len(records) == 3
    for user, row in records:
        assert (user, row.asked_by, row.workspace) == (system.admin, "Phone, the owner", name)
    counts = {row.object_id: row.counts for _user, row in records if row.kind is Deleted.PLANT}
    assert counts[plant.pk][Counted.PRODUCTION_VALUES] > 0


def test_an_empty_workspace_goes_the_same_way(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _plant = make_plant(monkeypatch)
    empty = Tenant.objects.create(name="Empty workspace")
    Membership.objects.create(user=system.member, tenant=empty, role=WorkspaceRole.ADMIN)
    delete_workspace(operator_of(system), empty.pk)

    purge = partial(purge_workspace_now, operator_of(system), empty.pk)
    another_deletion = purge(asked_by="The owner", seen=NOW + DAY)
    begun = purge(asked_by="The owner", seen=NOW)
    again = purge(asked_by="Again", seen=NOW)
    assert (another_deletion, begun, again) == (False, True, False)
    with raises_code(ErrorCode.TRASH_RETENTION_EXPIRED):
        restore_workspace(operator_of(system), empty.pk)
    purge_all(NOW)

    assert not Tenant.objects.filter(pk=empty.pk).exists()
    (entry,) = deletion_records()
    assert deletion_of(entry).asked_by == "The owner"


def test_a_workspace_gone_for_good_has_no_plant_left_to_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    clock = Clock(monkeypatch)
    ids = system.tenant.pk, plant.region_id, plant.pk
    delete_workspace(operator_of(system), system.tenant.pk)
    clock.at = NOW + RETENTION
    purge_all(clock.at)

    with transaction.atomic():
        assert lock_plant_for_forecast(*ids) is None


def test_a_purge_that_breaks_goes_on_with_one_record(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    revised_observation(system, plant, 3)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    begun = purge_now(operator_of(system), plant.region_id, asked_by="The owner", seen=NOW)
    again = purge_now(operator_of(system), plant.region_id, asked_by="Again", seen=NOW)
    assert (begun, again) == (True, False)

    delete, calls = trash._delete, [0]

    def breaking(*args: Any, **options: Any) -> Any:
        calls[0] += 1
        if calls[0] == 4:
            raise RuntimeError("the worker stopped")
        return delete(*args, **options)

    with monkeypatch.context() as broken:
        broken.setattr(trash, "_delete", breaking)
        with pytest.raises(ItemsFailedError):
            purge_expired(NOW)
    assert calls[0] == 4
    assert Region.objects.filter(pk=plant.region_id).exists()
    with raises_code(ErrorCode.TRASH_RETENTION_EXPIRED):
        restore_region(Member(system.member), system.tenant.pk, plant.region_id)

    purge_expired(NOW + DAY)

    assert not Region.objects.filter(pk=plant.region_id).exists()
    (entry,) = deletion_records()
    assert (entry.user, deletion_of(entry).asked_by) == (system.admin, "The owner")


def test_a_plant_restored_at_the_same_moment_is_not_deleted_for_good(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)

    _restored, begun = behind_open_transaction(
        lambda: restore_region(Member(system.member), system.tenant.pk, plant.region_id),
        lambda: purge_now(operator_of(system), plant.region_id, asked_by="The owner", seen=NOW),
        expect_waiter="blocks",
    )

    assert not begun
    assert not deletion_records().exists()


def test_a_plant_that_was_already_leaving_has_one_record(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    sibling_plant(system)
    trash_region(operator_of(system), system.tenant.pk, plant.region_id)
    purge_now(operator_of(system), plant.region_id, asked_by="The first caller", seen=NOW)
    delete_workspace(operator_of(system), system.tenant.pk)
    purge_workspace_now(operator_of(system), system.tenant.pk, asked_by="The owner", seen=NOW)

    records = [deletion_of(entry) for entry in deletion_records()]
    (own,) = (
        record for record in records if (record.kind, record.object_id) == (Deleted.PLANT, plant.pk)
    )
    assert own.asked_by == "The first caller"
    assert len(records) == 3


def test_a_score_that_fails_does_not_stop_the_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)

    def failing(*_args: object) -> None:
        raise RuntimeError("no score")

    monkeypatch.setattr(trash, "live_score", failing)
    purge_expired(NOW + RETENTION)

    assert not Region.objects.filter(pk=plant.region_id).exists()
    (entry,) = deletion_records()
    assert deletion_of(entry).live_score is None


def test_a_plant_its_firm_deleted_leaves_a_record_too(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    trash_region(Member(system.member), system.tenant.pk, plant.region_id)
    purge_expired(NOW + RETENTION)

    (entry,) = deletion_records()
    record = deletion_of(entry)
    assert (entry.user, record.object_id, record.asked_by) == (system.member, plant.pk, "")


def test_a_plant_we_deleted_keeps_who_asked_away_from_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    trash_region(
        operator_of(system), system.tenant.pk, plant.region_id, asked_by="Phone, the owner"
    )
    assert "Phone" not in repr(list(AuditEvent.objects.values()))
    purge_expired(NOW + RETENTION)

    (entry,) = deletion_records()
    assert (entry.user, deletion_of(entry).asked_by) == (system.admin, "Phone, the owner")


def test_only_an_operator_deletes_a_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    stranger = Platform(system.member)
    acts: tuple[Callable[[], bool], ...] = (
        partial(purge_now, stranger, plant.region_id, asked_by="x", seen=NOW),
        partial(delete_workspace, stranger, system.tenant.pk),
        partial(restore_workspace, stranger, system.tenant.pk),
        partial(purge_workspace_now, stranger, system.tenant.pk, asked_by="x", seen=NOW),
    )
    for act in acts:
        with pytest.raises(ForbiddenError):
            act()
    assert deleted_at(Tenant, system.tenant.pk) is None


def test_a_database_restore_postpones_a_workspace_with_its_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    clock = Clock(monkeypatch)
    delete_workspace(operator_of(system), system.tenant.pk)
    clock.at = NOW + 40 * DAY

    with transaction.atomic():
        postponed = postpone_purges(clock.at)
    purge_all(clock.at)
    restored = restore_workspace(operator_of(system), system.tenant.pk)

    assert (postponed, restored) == ([plant.region_id], True)
    assert deleted_at(Region, plant.region_id) is None


def test_every_link_to_a_workspace_has_a_rule() -> None:
    """A new link needs a decision in `pyracast.workspace_deletion`: what refuses the deletion is
    removed there by name, and what cascades must not be a record we keep."""
    links: list[Any] = [
        link
        for link in Tenant._meta.get_fields(include_hidden=True)
        if link.auto_created and not link.concrete
    ]
    rules = {
        f"{link.related_model._meta.label}.{link.field.name}": link.on_delete.__name__
        for link in links
    }
    assert rules == {
        "accounts.Membership.tenant": "CASCADE",
        "accounts.WorkspaceAdminChange.tenant": "PROTECT",
        "accounts.WorkspaceInvitation.tenant": "CASCADE",
        "accounts.WorkspaceMemberRemoval.tenant": "PROTECT",
        "accounts.WorkspaceTrialRoles.tenant": "CASCADE",
        "links.SourceAccount.workspace": "CASCADE",
        "notifications.UnreachableAddress.tenant": "CASCADE",
        "outreach.Contact.tenant": "CASCADE",
        "outreach.OutreachMail.tenant": "SET_NULL",
        "outreach.WorkspaceCallRecord.tenant": "CASCADE",
        "regions.Region.tenant": "PROTECT",
    }
