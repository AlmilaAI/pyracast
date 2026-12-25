from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError, connection, transaction

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.db import read_snapshot, violated_constraint
from pyracast.errors import (
    ConflictError,
    DomainError,
    ErrorCode,
    ForbiddenError,
    retryable_database_code,
)
from pyracast.local_time import local_slot
from pyracast.plants.models import (
    MethodIssueOrigin,
    MountingType,
    Plant,
)
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.concurrency import (
    behind_open_transaction,
    committed_elsewhere,
    row_locked_elsewhere,
)
from tests.support.method_issues import capacity_of, enroll, neutral_plant, pending_slot
from tests.support.plant_operations import set_plant_mounting
from tests.support.provider_rows import with_provider_rows
from tests.support.retrospective import DAY, NOW, SLOT, TIMES, held_issue, retrospective_plant
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

type SqlValue = int | str | date | datetime | UUID | None


@pytest.mark.parametrize("fault", ["disabled", "quota-one"])
def test_past_forecasts_keep_the_morning_time_during_provider_faults(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from pyracast.method_forecasts.retrospective import computable_period

    system, plant, _ = retrospective_plant(monkeypatch)
    system = with_provider_rows(system)
    changes = {"enabled": False} if fault == "disabled" else {"daily_quota": 1}
    type(system.account).objects.filter(pk=system.account.pk).update(**changes)

    period = computable_period(plant, NOW)
    assert period is not None
    assert period.times == TIMES


@pytest.mark.parametrize(
    "boundary",
    ["today", "facts", "job", "live", "same_day", "before_first_light", "retrospective", "history"],
)
def test_the_period_ends_before_live_work_and_starts_after_weather_and_meter_history(
    monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from pyracast.method_forecasts.retrospective import Period, computable_period

    system, plant = neutral_plant(monkeypatch)
    plant.refresh_from_db()
    facts = enroll(system, plant, monkeypatch, at=SLOT if boundary == "facts" else NOW)
    first, last = date(2026, 4, 4), date(2026, 11, 30)
    if boundary == "history":
        first = date(2026, 6, 30)
        type(facts).objects.create(
            plant=plant,
            revision=2,
            altitude_m=1000,
            latitude=system.region.latitude,
            longitude=system.region.longitude,
            history_from=date(2026, 5, 1),
            recorded_at=NOW,
            actor=system.admin,
            reason="Revised history start",
        )
    elif boundary == "job":
        pending_slot(plant, SLOT)
        pending_slot(plant, SLOT + timedelta(days=2))
        last = DAY - timedelta(days=1)
    elif boundary == "facts":
        last = DAY - timedelta(days=1)
    elif boundary == "live":
        held_issue(facts, origin=MethodIssueOrigin.LIVE, issued_at=SLOT)
        last = DAY - timedelta(days=1)
    elif boundary in ("same_day", "before_first_light"):
        start = datetime.combine(DAY, time.min, ZoneInfo(system.region.timezone))
        cutoff = start + timedelta(hours=7)
        slot = cutoff + timedelta(hours=2 if boundary == "same_day" else -1)
        held_issue(
            facts, origin=MethodIssueOrigin.LIVE, slot=slot, issued_at=slot, cutoff_at=cutoff
        )
        if boundary == "before_first_light":
            last = DAY - timedelta(days=1)
    elif boundary == "retrospective":
        held_issue(facts)
    assert computable_period(plant, NOW) == Period(first, last, TIMES)


@pytest.mark.parametrize(
    "missing",
    ["facts", "configuration", "tracking", "approval", "zone", "days", "active", "facts_cell"],
)
def test_the_period_requires_an_approved_tracking_plant_with_eligible_days(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    from pyracast.method_forecasts.retrospective import computable_period

    if missing == "facts":
        _, plant = neutral_plant(monkeypatch)
    else:
        system, plant, _ = retrospective_plant(monkeypatch)
        if missing == "configuration":
            Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
        elif missing == "tracking":
            assert plant.current_configuration_id is not None
            set_plant_mounting(plant, MountingType.FIXED)
        elif missing == "approval":
            Region.objects.filter(pk=system.region.pk).update(status="suspended")
        elif missing == "zone":
            Region.objects.filter(pk=system.region.pk).update(timezone="Australia/Sydney")
        elif missing == "days":
            pending_slot(plant, datetime(2026, 4, 3, 5, 40, tzinfo=UTC))
        elif missing == "active":
            trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        elif missing == "facts_cell":
            Region.objects.filter(pk=system.region.pk).update(latitude=39.5, longitude=35.5)
    plant.refresh_from_db()
    assert computable_period(plant, NOW) is None


@pytest.mark.parametrize("role", ["viewer", "administrator", "staff", "inactive"])
def test_only_platform_administrators_can_start_a_calculation(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    if role == "administrator":
        assert (
            Membership.objects.get(tenant=system.tenant, user=system.member).role
            == WorkspaceRole.ADMIN
        )
        actor = system.member
    else:
        actor = User.objects.create(
            username=role,
            is_staff=role in {"staff", "inactive"},
            is_superuser=role == "inactive",
            is_active=role != "inactive",
        )
        if role == "viewer":
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.VIEWER)
    with pytest.raises(ForbiddenError) as error:
        start_retrospective(
            actor,
            system.region.pk,
            DAY,
            DAY,
            TIMES,
            expected_facts=facts.pk,
            expected_capacity=capacity_of(facts.plant).pk,
            now=NOW,
        )
    assert error.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()


@pytest.mark.parametrize(
    ("case", "code", "field"),
    [
        ("stale", ErrorCode.CONFLICT, None),
        ("early", ErrorCode.DATE_OUT_OF_RANGE, "first_day"),
        ("late", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("today", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("reversed", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("job", ErrorCode.DATE_OUT_OF_RANGE, "last_day"),
        ("foreign", ErrorCode.INVALID_REQUEST, "times"),
        ("repeated", ErrorCode.INVALID_REQUEST, "times"),
        ("empty", ErrorCode.INVALID_REQUEST, "times"),
        ("large", ErrorCode.INVALID_REQUEST, "last_day"),
        ("trashed", ErrorCode.NOT_FOUND, None),
    ],
)
def test_invalid_calculations_store_neither_a_request_nor_units(
    monkeypatch: pytest.MonkeyPatch, case: str, code: ErrorCode, field: str | None
) -> None:
    from pyracast.method_forecasts import retrospective
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit

    system, plant, facts = retrospective_plant(monkeypatch)
    first = last = DAY
    now = NOW
    times: tuple[str, ...] = TIMES[:1]
    if case == "early":
        first = date(2026, 4, 3)
    elif case == "late":
        held_issue(facts, origin=MethodIssueOrigin.LIVE, issued_at=SLOT)
    elif case == "today":
        last = NOW.date()
    elif case == "reversed":
        last -= timedelta(days=1)
    elif case == "job":
        pending_slot(plant, SLOT)
    elif case == "foreign":
        times = ("10:50",)
    elif case == "repeated":
        times = (TIMES[0], TIMES[0])
    elif case == "empty":
        times = ()
    elif case == "large":
        first = date(2026, 4, 4)
        last = first + timedelta(days=retrospective.MAX_UNITS)
        now = datetime.combine(last + timedelta(days=2), NOW.timetz())
        pending_slot(plant, now)
    elif case == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    with pytest.raises(DomainError) as error:
        retrospective.start_retrospective(
            system.admin,
            system.region.pk,
            first,
            last,
            times,
            expected_facts=facts.pk + int(case == "stale"),
            expected_capacity=capacity_of(facts.plant).pk,
            now=now,
        )
    assert (error.value.code, error.value.field) == (code, field)
    if case == "trashed":
        assert error.value.status == 404
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()


def test_a_plant_locked_elsewhere_refuses_start_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, plant, facts = retrospective_plant(monkeypatch)
    with row_locked_elsewhere(Plant, plant.pk), pytest.raises(OperationalError) as error:
        start_retrospective(
            system.admin,
            system.region.pk,
            DAY,
            DAY,
            TIMES,
            expected_facts=facts.pk,
            expected_capacity=capacity_of(facts.plant).pk,
            now=NOW,
        )
    assert retryable_database_code(error.value) == ErrorCode.BUSY
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()


@pytest.mark.parametrize("all_held", [False, True])
def test_start_pins_its_own_facts_and_marks_held_updates_done(
    monkeypatch: pytest.MonkeyPatch, all_held: bool
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    other = sibling_plant(system)
    enroll(system, other, monkeypatch, at=NOW + timedelta(seconds=1))
    held_issue(facts, slot=SLOT - timedelta(hours=1))
    if all_held:
        held_issue(facts)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    assert (request.facts_id, request.actor_id, request.created_at) == (
        facts.pk,
        system.admin.pk,
        NOW,
    )
    assert request.times == list(TIMES)
    assert (request.status, request.finished_at) == (
        ("finished", NOW) if all_held else ("open", None)
    )
    assert list(
        request.units.order_by("slot_at").values_list("target_date", "slot_at", "status", "outcome")
    ) == [
        (DAY, SLOT, "done" if all_held else "pending", "already_there" if all_held else ""),
    ]


def test_two_connections_can_start_only_one_open_request(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)

    def start() -> RetrospectiveRequest:
        return start_retrospective(
            system.admin,
            system.region.pk,
            DAY - timedelta(days=1),
            DAY,
            TIMES,
            expected_facts=facts.pk,
            expected_capacity=capacity_of(facts.plant).pk,
            now=NOW,
        )

    def contend() -> None:
        with pytest.raises(OperationalError) as busy:
            start()
        assert retryable_database_code(busy.value) == ErrorCode.BUSY

    first, _ = behind_open_transaction(start, contend)
    with pytest.raises(ConflictError) as already_open:
        start()
    assert already_open.value.code == ErrorCode.PENDING_REQUEST_LIMIT
    assert list(RetrospectiveRequest.objects.values_list("pk", flat=True)) == [first.pk]
    assert first.units.count() == 2


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ({}, "retrospectiverequest_open_plant_uniq"),
        (
            {"status": "finished", "finished_at": NOW, "first_day": DAY + timedelta(days=1)},
            "retrospectiverequest_days_chk",
        ),
        ({"finished_at": NOW}, "retrospectiverequest_finished_chk"),
    ],
)
def test_postgresql_refuses_an_invalid_request(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, SqlValue], constraint: str
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, plant, facts = retrospective_plant(monkeypatch)
    if not change:
        start_retrospective(
            system.admin,
            system.region.pk,
            DAY,
            DAY,
            TIMES,
            expected_facts=facts.pk,
            expected_capacity=capacity_of(facts.plant).pk,
            now=NOW,
        )
    values: dict[str, SqlValue] = {
        "plant_id": plant.pk,
        "capacity_id": capacity_of(plant).pk,
        "facts_id": facts.pk,
        "actor_id": system.admin.pk,
        "first_day": DAY,
        "last_day": DAY,
        "created_at": NOW,
        "status": "open",
        "finished_at": None,
    }
    with (
        pytest.raises(IntegrityError) as error,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "INSERT INTO method_forecasts_retrospectiverequest "
            "(plant_id, capacity_id, facts_id, actor_id, first_day, last_day, times, created_at, "
            "status, finished_at) "
            "VALUES (%(plant_id)s, %(capacity_id)s, %(facts_id)s, %(actor_id)s, %(first_day)s, "
            "%(last_day)s, '[\"09:50\"]', %(created_at)s, %(status)s, %(finished_at)s)",
            values | change,
        )
    assert violated_constraint(error.value) == constraint


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ({"status": "done", "finished_at": NOW}, "retrospectiveunit_finished_chk"),
        ({"outcome": "computed"}, "retrospectiveunit_finished_chk"),
        ({"reason": "method_error"}, "retrospectiveunit_refusal_chk"),
        (
            {"status": "done", "outcome": "not_computed", "reason": "issued", "finished_at": NOW},
            "retrospectiveunit_reason_chk",
        ),
        ({"lease_token": uuid4(), "lease_expires_at": NOW}, "retrospectiveunit_lease_chk"),
        ({"slot_at": SLOT}, "retrospectiveunit_request_slot_uniq"),
    ],
)
def test_postgresql_refuses_an_invalid_unit(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, SqlValue], constraint: str
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    values: dict[str, SqlValue] = {
        "request_id": request.pk,
        "target_date": DAY,
        "slot_at": SLOT - timedelta(hours=1),
        "status": "pending",
        "outcome": "",
        "reason": "",
        "attempts": 0,
        "lease_token": None,
        "lease_expires_at": None,
        "available_at": NOW,
        "finished_at": None,
    }
    with (
        pytest.raises(IntegrityError) as error,
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "INSERT INTO method_forecasts_retrospectiveunit "
            "(request_id, target_date, slot_at, status, outcome, reason, attempts, lease_token, "
            "lease_expires_at, available_at, finished_at) VALUES "
            "(%(request_id)s, %(target_date)s, %(slot_at)s, %(status)s, %(outcome)s, %(reason)s, "
            "%(attempts)s, %(lease_token)s, %(lease_expires_at)s, "
            "%(available_at)s, %(finished_at)s)",
            values | change,
        )
    assert violated_constraint(error.value) == constraint


def test_page_shows_progress_and_reasons_for_recent_requests_without_forecast_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import asdict

    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
    from pyracast.method_forecasts.retrospective import retrospective_page, start_retrospective
    from pyracast.method_forecasts.retrospective_progress import run_snapshot

    system, plant, facts = retrospective_plant(monkeypatch)
    for days in range(1, 12):
        stamp = NOW - timedelta(days=days)
        RetrospectiveRequest.objects.create(
            plant=plant,
            capacity=capacity_of(plant),
            facts=facts,
            actor=system.admin,
            first_day=DAY,
            last_day=DAY,
            times=list(TIMES),
            created_at=stamp,
            status="finished",
            finished_at=stamp,
        )
    held_issue(facts, slot=SLOT - timedelta(hours=1))
    first, last = date(2026, 4, 4), date(2026, 11, 30)
    with read_snapshot():
        before = retrospective_page(system.region.pk, NOW)
    assert before is not None
    assert before.default_days == (first, last)
    assert before.expected_facts == facts.pk
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    request.units.filter(status="pending").update(
        status="done",
        outcome="not_computed",
        reason="too_few_members",
        finished_at=NOW,
    )
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        for clock in TIMES:
            slot = local_slot(day - timedelta(days=1), clock, ZoneInfo(system.region.timezone))
            assert slot is not None
            if day != DAY:
                held_issue(facts, day=day, slot=slot)
    assert RetrospectiveUnit.objects.filter(request=request).count() == 1
    with read_snapshot():
        page = retrospective_page(system.region.pk, NOW, shown=request.pk)
        snapshot = run_snapshot(
            system.region.pk, request.pk, now=NOW, all_results=False, reason=None, page=1
        )
    assert page is not None
    assert page.open_request_id == request.pk
    assert page.default_days is None
    assert snapshot is not None
    progress = snapshot.progress
    assert (progress.id, progress.actor_name) == (request.pk, system.admin.username)
    assert (progress.total, progress.already_there, progress.not_computed_count) == (1, 0, 1)
    (failure,) = snapshot.failures
    (span,) = failure.ranges
    assert (span.first, span.last, span.time, failure.reason) == (
        DAY,
        DAY,
        TIMES[0],
        "too_few_members",
    )
    assert [row.progress.created_at for row in page.other_calculations] == [
        NOW - timedelta(days=i) for i in range(1, 11)
    ]
    data = repr((asdict(page), asdict(snapshot)))
    assert "steps" not in data
    assert "energy_mwh" not in data


def test_a_region_without_enrolled_work_has_no_calculable_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.retrospective import retrospective_page, start_retrospective
    from tests.support.trash_operations import sibling

    system, plant = neutral_plant(monkeypatch)
    other = sibling(system)
    with read_snapshot():
        assert retrospective_page(other.pk, NOW) is None
        page = retrospective_page(system.region.pk, NOW)
    assert page is not None
    assert page.period is None
    assert page.expected_facts is None
    assert page.open_request_id is None
    assert page.default_days is None
    assert page.other_calculations == ()
    with pytest.raises(DomainError) as error:
        start_retrospective(
            system.admin,
            system.region.pk,
            DAY,
            DAY,
            TIMES,
            expected_facts=1,
            expected_capacity=1,
            now=NOW,
        )
    assert (error.value.code, error.value.field) == (ErrorCode.DATE_OUT_OF_RANGE, "first_day")
    facts = enroll(system, plant, monkeypatch, at=NOW)
    with read_snapshot():
        disabled = retrospective_page(system.region.pk, NOW)
    assert disabled is not None
    assert disabled.expected_facts == facts.pk
    assert disabled.period is not None
    assert disabled.period.times == TIMES


def test_start_rechecks_an_active_plant_after_resolving_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import retrospective
    from pyracast.method_forecasts.runtime import lock_plant_for_forecast

    system, _, facts = retrospective_plant(monkeypatch)

    def lock(
        tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
    ) -> Plant | None:
        committed_elsewhere(lambda: trash_region(Member(system.member), tenant_id, region_id))
        return lock_plant_for_forecast(tenant_id, region_id, plant_id, nowait=nowait)

    monkeypatch.setattr(retrospective, "lock_plant_for_forecast", lock)
    with pytest.raises(DomainError) as error:
        retrospective.start_retrospective(
            system.admin,
            system.region.pk,
            DAY,
            DAY,
            TIMES,
            expected_facts=facts.pk,
            expected_capacity=capacity_of(facts.plant).pk,
            now=NOW,
        )
    assert (error.value.code, error.value.status) == (ErrorCode.NOT_FOUND, 404)


def test_an_open_request_blocks_start_even_when_all_requested_keys_are_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    held_issue(facts)
    with pytest.raises(ConflictError) as error:
        start_retrospective(
            system.admin,
            system.region.pk,
            DAY,
            DAY,
            TIMES,
            expected_facts=facts.pk,
            expected_capacity=capacity_of(facts.plant).pk,
            now=NOW,
        )
    assert error.value.code == ErrorCode.PENDING_REQUEST_LIMIT
    assert type(request).objects.get().pk == request.pk


def test_a_request_cannot_attach_facts_from_another_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest

    system, plant, _ = retrospective_plant(monkeypatch)
    region = Region.objects.create(
        tenant=Tenant.objects.create(name="Other workspace"),
        name="Other site",
        latitude=39,
        longitude=35,
        timezone=system.region.timezone,
    )
    other = Plant.objects.create(region=region, name="Other plant")
    facts = enroll(system, other, monkeypatch, at=NOW)
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        RetrospectiveRequest.objects.create(
            plant=plant,
            capacity=capacity_of(plant),
            facts=facts,
            actor=system.admin,
            first_day=DAY,
            last_day=DAY,
            times=list(TIMES),
            created_at=NOW,
        )
    assert violated_constraint(error.value) == "retrospectiverequest_facts_plant_fk"
    assert not RetrospectiveRequest.objects.exists()


def test_start_does_not_report_other_constraint_failures_as_open_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.method_forecasts.retrospective import start_retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    former_admin = User.objects.create(username="former_admin", is_staff=True, is_superuser=True)
    User.objects.filter(pk=former_admin.pk).delete()
    with pytest.raises(IntegrityError) as error:
        start_retrospective(
            former_admin,
            system.region.pk,
            DAY,
            DAY,
            TIMES,
            expected_facts=facts.pk,
            expected_capacity=capacity_of(facts.plant).pk,
            now=NOW,
        )
    constraint = violated_constraint(error.value)
    assert constraint is not None
    assert "actor_id" in constraint
    assert not RetrospectiveRequest.objects.exists()
