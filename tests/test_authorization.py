import ast
import itertools
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.http import HttpResponseBase
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts import authorization, support
from pyracast.accounts.authorization import (
    is_platform_admin,
    require_platform_admin,
    requires_admin_mfa,
)
from pyracast.accounts.models import (
    Membership,
    SupportClosing,
    SupportVisit,
    Tenant,
    WorkspaceRole,
)
from pyracast.errors import ErrorCode, ForbiddenError
from tests.support.support_visits import changes, editing_on, operator_in_visit

SOURCE = Path(__file__).resolve().parents[1] / "src" / "pyracast"
AUTHORITIES = ("authorize", "authorize_change")


def _workspace() -> tuple[Tenant, User, User, User]:
    tenant = Tenant.objects.create(name="Workspace")
    administrator = User.objects.create_user(username="administrator")
    viewer = User.objects.create_user(username="viewer")
    outsider = User.objects.create_user(username="outsider")
    Membership.objects.create(user=administrator, tenant=tenant, role=WorkspaceRole.ADMIN)
    Membership.objects.create(user=viewer, tenant=tenant, role=WorkspaceRole.VIEWER)
    return tenant, administrator, viewer, outsider


def _authority(name: str, access: Any, tenant_id: int, **options: Any) -> Any:
    with transaction.atomic():
        return getattr(authorization, name)(access, tenant_id, **options)


def _refusal(name: str, access: Any, tenant_id: int, **options: Any) -> ErrorCode:
    with pytest.raises(ForbiddenError) as refused:
        _authority(name, access, tenant_id, **options)
    return refused.value.code


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("name", AUTHORITIES)
def test_a_member_acts_with_their_current_role_and_only_their_own_membership(name: str) -> None:
    tenant, administrator, viewer, outsider = _workspace()
    admin_row = Membership.objects.get(tenant=tenant, user=administrator)
    viewer_row = Membership.objects.get(tenant=tenant, user=viewer)

    assert _authority(
        name, authorization.Member(administrator), tenant.pk
    ) == authorization.Authority(tenant.pk, administrator, True, admin_row)
    assert _authority(name, authorization.Member(viewer), tenant.pk) == authorization.Authority(
        tenant.pk, viewer, False, viewer_row
    )
    assert _authority(
        name, authorization.Member(viewer), tenant.pk, role=WorkspaceRole.VIEWER
    ) == authorization.Authority(tenant.pk, viewer, False, viewer_row)
    assert (
        _refusal(name, authorization.Member(outsider), tenant.pk) == ErrorCode.MEMBERSHIP_REQUIRED
    )
    assert (
        _refusal(name, authorization.Member(viewer), tenant.pk, role=WorkspaceRole.ADMIN)
        == ErrorCode.WORKSPACE_ADMIN_REQUIRED
    )
    assert (
        _refusal(name, authorization.Member(administrator), tenant.pk, role=WorkspaceRole.VIEWER)
        == ErrorCode.ADMIN_EDITS_DIRECTLY
    )

    demoted = authorization.Member(administrator)
    Membership.objects.filter(pk=admin_row.pk).update(role=WorkspaceRole.VIEWER)
    authority = _authority(name, demoted, tenant.pk)
    assert (authority.administrator, authority.membership.role) == (False, WorkspaceRole.VIEWER)
    User.objects.filter(pk=viewer.pk).update(is_active=False)
    assert _refusal(name, authorization.Member(viewer), tenant.pk) == ErrorCode.MEMBERSHIP_REQUIRED


@pytest.mark.django_db(transaction=True)
def test_an_open_visit_reads_as_the_administrator_without_a_membership() -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    _, visit = operator_in_visit(tenant)
    assert authorization.authorize(_support(visit), tenant.pk) == (
        authorization.Authority(tenant.pk, visit.user, True, None)
    )
    assert (
        authorization.authorize(_support(visit), tenant.pk, role=WorkspaceRole.ADMIN).administrator
        is True
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("end", ["closed", "expired", "other_workspace"])
def test_a_visit_reads_only_while_open_and_only_its_workspace(
    end: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    _, visit = operator_in_visit(tenant)
    if end == "closed":
        support.close(visit, SupportClosing.LEFT)
    if end == "expired":
        monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
    if end == "other_workspace":
        tenant = Tenant.objects.create(name="Another workspace")
    assert _refusal("authorize", _support(visit), tenant.pk) == (ErrorCode.SUPPORT_ENDED)


def _while_held[T](call: Callable[[], T], *locks: Callable[[], object]) -> tuple[T | Any, float]:
    def run() -> tuple[T | Any, float]:
        started = time.monotonic()
        try:
            return call(), time.monotonic() - started
        except PermissionDenied as error:
            return error, time.monotonic() - started
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        for lock in locks:
            lock()
        return pool.submit(run).result(timeout=30)


def _support(visit: SupportVisit) -> authorization.Support:
    return authorization.Support(visit, authorization.VisitAct("POST", "regions/plants", 7))


@pytest.mark.django_db(transaction=True)
def test_a_visit_changes_as_the_administrator_only_while_editing() -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    assert _refusal("authorize_change", _support(visit), tenant.pk) == ErrorCode.SUPPORT_READ_ONLY
    assert not changes().objects.exists()
    editing_on(client, visit)
    assert _authority("authorize_change", _support(visit), tenant.pk) == (
        authorization.Authority(tenant.pk, visit.user, True, None)
    )
    assert _authority(
        "authorize_change", _support(visit), tenant.pk, role=WorkspaceRole.ADMIN
    ) == authorization.Authority(tenant.pk, visit.user, True, None)
    assert (
        _refusal("authorize_change", _support(visit), tenant.pk, role=WorkspaceRole.VIEWER)
        == ErrorCode.ADMIN_EDITS_DIRECTLY
    )
    assert list(changes().objects.values_list("visit_id", "method", "resource", "site_id")) == [
        (visit.pk, "POST", "regions/plants", 7),
        (visit.pk, "POST", "regions/plants", 7),
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "end", ["other_workspace", "closed", "expired", "inactive", "not_staff", "not_superuser"]
)
def test_a_visit_change_is_refused_and_rolled_back_once_the_visit_or_its_rights_end(
    end: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    editing_on(client, visit)
    if end == "other_workspace":
        tenant = Tenant.objects.create(name="Another workspace")
    if end == "closed":
        support.close(visit, SupportClosing.LEFT)
    if end == "expired":
        monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
    flags = {"inactive": "is_active", "not_staff": "is_staff", "not_superuser": "is_superuser"}
    if end in flags:
        User.objects.filter(pk=visit.user_id).update(**{flags[end]: False})

    def change() -> None:
        with transaction.atomic():
            Tenant.objects.create(name="Written before the check")
            authorization.authorize_change(_support(visit), tenant.pk)

    with pytest.raises(ForbiddenError) as refused:
        change()
    assert refused.value.code == ErrorCode.SUPPORT_ENDED
    assert not Tenant.objects.filter(name="Written before the check").exists()
    assert not changes().objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("name", AUTHORITIES)
@pytest.mark.parametrize(
    ("flags", "allowed"),
    [
        ({}, True),
        ({"is_staff": False}, False),
        ({"is_superuser": False}, False),
        ({"is_active": False}, False),
    ],
)
def test_the_console_acts_as_the_administrator_only_as_an_active_staff_superuser(
    name: str, flags: dict[str, bool], allowed: bool
) -> None:
    tenant = Tenant.objects.create(name="Workspace")
    operator = User.objects.create_user(username="operator", is_staff=True, is_superuser=True)
    for flag, value in flags.items():
        setattr(operator, flag, value)
    operator.save()
    access = authorization.Platform(operator)
    if allowed:
        assert _authority(name, access, tenant.pk) == authorization.Authority(
            tenant.pk, operator, True, None
        )
    else:
        assert _refusal(name, access, tenant.pk) == ErrorCode.PLATFORM_ADMIN_REQUIRED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("authorize", [authorization.authorize, authorization.authorize_change])
def test_an_unknown_workspace_access_raises_before_any_workspace_query(
    authorize: Callable[[authorization.WorkspaceAccess, int], authorization.Authority],
) -> None:
    @dataclass(frozen=True)
    class FutureWorkspaceAccess:
        user: User

    tenant = Tenant.objects.create(name="Workspace")
    operator = User.objects.create_user(username="operator", is_staff=True, is_superuser=True)
    access = cast(authorization.WorkspaceAccess, FutureWorkspaceAccess(operator))

    with (
        transaction.atomic(),
        CaptureQueriesContext(connection) as queries,
        pytest.raises(AssertionError, match="FutureWorkspaceAccess"),
    ):
        authorize(access, tenant.pk)

    assert queries.captured_queries == []


def test_an_unknown_workspace_access_names_no_one_who_acted() -> None:
    @dataclass(frozen=True)
    class FutureWorkspaceAccess:
        user: User

    access = cast(authorization.WorkspaceAccess, FutureWorkspaceAccess(User(username="operator")))

    with pytest.raises(AssertionError, match="FutureWorkspaceAccess"):
        authorization.ActedBy.of(access)


def test_only_an_action_by_a_person_names_that_person() -> None:
    member = User(username="member")

    assert authorization.ActedBy.of(authorization.Member(member)).person is member
    with pytest.raises(ValueError, match="An automatic action names no person"):
        _ = authorization.ActedBy.system().person


def test_one_mechanism_decides_authority_below_the_api() -> None:
    for name in ("confirm_access", "tenant_membership", "authorize_workspace_admin", "Reader"):
        assert not hasattr(authorization, name), name
    flagged = sorted(
        f"{path.relative_to(SOURCE)}:{node.lineno}"
        for path in SOURCE.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(
            argument.arg == "platform"
            for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        )
    )
    assert flagged == []


@pytest.mark.parametrize(
    ("active", "staff", "superuser"), list(itertools.product((True, False), repeat=3))
)
def test_platform_administrator_is_an_active_staff_superuser(
    active: bool, staff: bool, superuser: bool
) -> None:
    user = User(username="operator", is_active=active, is_staff=staff, is_superuser=superuser)
    assert is_platform_admin(user) is (active and staff and superuser)
    assert requires_admin_mfa(user) is (staff or superuser)
    if active and staff and superuser:
        require_platform_admin(user)
    else:
        with pytest.raises(PermissionDenied, match="Only Pyracast can do this"):
            require_platform_admin(user)


def test_anonymous_visitor_is_not_a_platform_administrator() -> None:
    assert not is_platform_admin(AnonymousUser())
    assert not requires_admin_mfa(AnonymousUser())


@pytest.mark.django_db(transaction=True)
def test_an_outsider_is_refused_before_the_tenant_lock_is_requested() -> None:
    tenant, _, _, outsider = _workspace()
    result, elapsed = _while_held(
        lambda: _authority(
            "authorize_change", authorization.Member(outsider), tenant.pk, role="admin"
        ),
        lambda: Tenant.objects.select_for_update().get(pk=tenant.pk),
    )
    assert isinstance(result, PermissionDenied)
    assert elapsed < 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("collection", ["members", "invitations"])
@pytest.mark.parametrize(("identity", "status"), [("administrator", 200), ("outsider", 403)])
def test_workspace_lists_answer_without_waiting_for_the_tenant_lock(
    collection: str, identity: str, status: int
) -> None:
    tenant, administrator, _, outsider = _workspace()
    client = Client(raise_request_exception=False)
    client.force_login(administrator if identity == "administrator" else outsider)
    response, elapsed = _while_held(
        lambda: client.get(f"/api/tenants/{tenant.pk}/{collection}/"),
        lambda: Tenant.objects.select_for_update().get(pk=tenant.pk),
    )
    assert isinstance(response, HttpResponseBase)
    assert response.status_code == status
    assert elapsed < 2


def test_only_an_authority_with_its_own_membership_acts_for_a_person() -> None:
    person = User(username="person")
    membership = Membership(user=person, role=WorkspaceRole.VIEWER)
    own = authorization.Authority(7, person, False, membership)
    assert authorization.own_membership(own) is membership
    with pytest.raises(ForbiddenError) as refused:
        authorization.own_membership(authorization.Authority(7, person, True, None))
    assert refused.value.code == ErrorCode.MEMBERSHIP_REQUIRED
