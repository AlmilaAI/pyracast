from datetime import date
from re import escape, search

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import EpiasError
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleBasis,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import DAY
from pyracast.metering.official_schedule_status import ScheduleSteps, schedule_steps
from pyracast.orchestration.delivery_health import DISPATCH_LAG, delivery_health
from pyracast.orchestration.waiting_steps import CHECK_KEY
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.platform_admin.read_models import plant_list_context
from pyracast.regions.operations import request_location_change, submit_region
from tests.support.api import verified_admin
from tests.support.domain import NOW, System, make_system
from tests.support.official_schedule import automatic_mapping, record_basis, stored_snapshot
from tests.support.official_schedule_jobs import TODAY, UNIT, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_plant_list_filters_plants_with_a_pending_location_change() -> None:
    system = make_system()
    other = submit_region(
        Member(system.member),
        system.tenant.pk,
        name="Other",
        latitude=41,
        longitude=30,
    )
    decide_review(system.admin, other.pk, ReviewDecision.REJECT, reason="Wrong coordinates.")
    request_location_change(
        Member(system.member),
        other.pk,
        system.tenant.pk,
        expected_revision=other.revision,
        latitude=41.1,
        longitude=31,
    )

    listed = plant_list_context("", "", "1", location_change="pending")
    page = verified_admin()[0].get(reverse("admin:index")).content.decode()

    assert [plant.id for plant in listed["plants"]] == [other.pk]
    assert f"{reverse('admin:workspace_plants')}?location_change=pending" in page
    assert "Location changes" in page


def _final_day(mapping: OfficialScheduleMapping, offset: int) -> None:
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - offset * DAY,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
    )


def _linked_plan(
    system: System, plant: Plant, case: str, *, number: int = 788
) -> OfficialScheduleMapping:
    mapping = automatic_mapping(
        system,
        plant,
        TODAY - 4 * DAY,
        NOW,
        provider_plant_id=number,
        plant_eic=f"40W{number:012d}X",
    )
    if case in ("basis", "basis_and_final"):
        stored_snapshot(mapping, TODAY, NOW)
    if case in ("final", "basis_and_final"):
        _final_day(mapping, 1)
    if case == "held":
        _failed_discovery(mapping, OfficialScheduleDiscoveryError.MAPPING_CHANGED)
    if case == "stopped":
        mapping.revoked_at = NOW
        mapping.save(update_fields=("revoked_at",))
        _failed_discovery(mapping, OfficialScheduleDiscoveryError.PROVIDER_FAILURE)
    return mapping


def _confirm_basis(system: System, mapping: OfficialScheduleMapping, starts_on: date) -> None:
    record_basis(
        OfficialScheduleBasis.objects.create(
            mapping=mapping,
            starts_on=starts_on,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            confirmed_by=system.admin,
            confirmed_at=NOW,
        )
    )


def _failed_discovery(
    mapping: OfficialScheduleMapping, error: OfficialScheduleDiscoveryError
) -> None:
    assert mapping.connection_revision is not None
    ScheduleDiscoveryJob.objects.create(
        connection_revision=mapping.connection_revision,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=error,
    )


@pytest.mark.parametrize(
    ("case", "steps"),
    [
        ("basis", ("Confirm basis",)),
        ("final", ("Try 1 day again",)),
        ("held", ("Review mapping",)),
        ("stopped", ("Review mapping",)),
        ("basis_and_final", ("Confirm basis", "Try 1 day again")),
    ],
)
def test_the_overview_links_to_each_waiting_plan_control(
    setup: tuple[System, Plant, JobProvider], case: str, steps: tuple[str, ...]
) -> None:
    system, plant, _ = setup
    _linked_plan(system, plant, case)
    client, _ = verified_admin()
    overview_url = reverse("admin:index")
    page = client.get(overview_url).content.decode()
    plan_url = reverse("admin:workspace_official_schedules", args=(plant.region_id,))
    assert page.index("Service health") < page.index("Plant schedule (KGÜP)")
    assert page.count(f'href="{plan_url}"') == 1
    assert f'href="{plan_url}">{plant.name}</a>' in page
    assert f"{system.tenant.name} · {system.region.name}" in page
    destinations = {
        "Review mapping": "?advanced=1#catalog-title",
        "Confirm basis": "#basis-title",
        "Try 1 day again": "#missed-title",
    }
    positions = []
    for step, fragment in destinations.items():
        href = f'href="{plan_url}{fragment}"'
        if step in steps:
            link = search(
                rf"{escape(href)}>\s*{escape(step)}\s*"
                rf'<span class="visually-hidden">\s*{escape(plant.name)}\s*</span>',
                page,
            )
            assert link is not None
            positions.append(link.start())
        else:
            assert href not in page
    assert positions == sorted(positions)
    if case == "basis":
        turkish = client.get(overview_url, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
        assert "Santral plan\u0131 (KGÜP)" in turkish
        assert "Ölçüm esas\u0131n\u0131 doğrula" in turkish


@pytest.mark.parametrize("case", ["no_connection", "waiting", "returning", "confirmed"])
def test_the_overview_omits_the_plant_schedule_panel_when_no_step_waits(
    setup: tuple[System, Plant, JobProvider], case: str
) -> None:
    system, plant, provider = setup
    if case == "waiting":
        manual_mapping(system, plant)
    if case == "returning":
        mapping = manual_mapping(system, plant)
        job = OfficialScheduleJob.objects.create(
            mapping=mapping, target_date=TODAY, available_at=NOW
        )
        provider.error = EpiasError("epias_request_failed", retryable=False, http_status=400)
        assert not run_official_schedule_job(job.pk, now=NOW)
    if case == "confirmed":
        mapping = automatic_mapping(system, plant, TODAY, NOW, unit=UNIT)
        stored_snapshot(mapping, TODAY, NOW)
        _confirm_basis(system, mapping, TODAY)
    page = verified_admin()[0].get(reverse("admin:index")).content.decode()
    assert "Plant schedule (KGÜP)" not in page


def test_workspace_users_cannot_open_the_console_overview(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    _final_day(manual_mapping(system, plant), 1)
    client = Client()
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    client.force_login(viewer)
    response = client.get(reverse("admin:index"))
    assert response.status_code == 302
    assert response.headers["Location"] == "/admin/login/?next=/admin/"


def test_overview_queries_follow_candidate_plants_instead_of_plan_days(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    mapping = automatic_mapping(system, plant, TODAY - 40 * DAY, NOW)
    client, _ = verified_admin()
    url = reverse("admin:index")

    def read() -> tuple[int, str]:
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url)
        assert response.status_code == 200
        return len(queries), response.content.decode()

    for offset in range(3):
        stored_snapshot(mapping, TODAY - offset * DAY, NOW)
    _final_day(mapping, 31)
    assert client.get(url).status_code == 200
    one, page = read()
    assert "Try 1 day again" in page
    for offset in range(32, 35):
        _final_day(mapping, offset)
    four, page = read()
    assert "Try 4 days again" in page
    assert four == one
    for offset in range(3, 30):
        stored_snapshot(mapping, TODAY - offset * DAY, NOW)
    thirty, _ = read()
    assert thirty == four
    other_plant = sibling_plant(system)
    unmapped, _ = read()
    assert unmapped == thirty
    other_mapping = automatic_mapping(
        system,
        other_plant,
        TODAY - 40 * DAY,
        NOW,
        provider_plant_id=789,
        plant_eic="40W000000000789X",
    )
    stored_snapshot(other_mapping, TODAY, NOW)
    _final_day(other_mapping, 31)
    two, page = read()
    assert page.count(">Confirm basis") == 2
    assert two == unmapped, (one, four, thirty, unmapped, two)


@pytest.mark.parametrize("reader", ["overview", "operations", "filtered_list", "health_check"])
def test_more_plants_with_a_plan_link_cost_no_more_statements(
    setup: tuple[System, Plant, JobProvider], reader: str
) -> None:
    system, plant, _ = setup
    client, _ = verified_admin()
    pages = {
        "overview": reverse("admin:index"),
        "operations": reverse("admin:workspace_operations"),
        "filtered_list": f"{reverse('admin:workspace_plants')}?issue={CHECK_KEY}",
    }

    def read() -> None:
        if reader == "health_check":
            report = delivery_health(NOW, DISPATCH_LAG)
            assert report.counts[CHECK_KEY] == linked
        else:
            assert client.get(pages[reader]).status_code == 200

    def statements() -> int:
        with CaptureQueriesContext(connection) as queries:
            read()
        return len(queries)

    counts = {}
    for linked in range(1, 5):
        _linked_plan(system, plant, "basis_and_final", number=800 + linked)
        if linked == 1:
            read()
        counts[linked] = statements()
        plant = sibling_plant(system)
    assert len(set(counts.values())) == 1, counts


def test_plants_read_together_keep_the_steps_each_has_alone(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, unlinked, _ = setup
    expected = {unlinked.pk: ScheduleSteps(review=False, basis=False, missed=0)}
    cases = {
        "basis": ScheduleSteps(review=False, basis=True, missed=0),
        "final": ScheduleSteps(review=False, basis=False, missed=1),
        "held": ScheduleSteps(review=True, basis=False, missed=0),
        "stopped": ScheduleSteps(review=True, basis=False, missed=0),
        "basis_and_final": ScheduleSteps(review=False, basis=True, missed=1),
    }
    for number, (case, steps) in enumerate(cases.items(), start=801):
        plant = sibling_plant(system)
        _linked_plan(system, plant, case, number=number)
        expected[plant.pk] = steps

    by_hand = sibling_plant(system)
    unmatched = _linked_plan(system, by_hand, "waiting", number=810)
    _failed_discovery(unmatched, OfficialScheduleDiscoveryError.UNMATCHED)
    OfficialScheduleMapping.objects.create(plant=by_hand, starts_on=TODAY - 4 * DAY)
    expected[by_hand.pk] = ScheduleSteps(review=False, basis=False, missed=0)

    for number, missing in ((812, False), (813, True)):
        replaced = sibling_plant(system)
        held = _linked_plan(system, replaced, "held", number=number)
        for offset in range(4 if missing else 5):
            stored_snapshot(held, TODAY - offset * DAY, NOW)
        _confirm_basis(system, held, held.starts_on)
        OfficialScheduleMapping.objects.create(plant=replaced, starts_on=TODAY)
        expected[replaced.pk] = ScheduleSteps(review=missing, basis=False, missed=0)

    later = sibling_plant(system)
    partly_confirmed = _linked_plan(system, later, "waiting", number=814)
    stored_snapshot(partly_confirmed, TODAY - 3 * DAY, NOW)
    _confirm_basis(system, partly_confirmed, TODAY - 2 * DAY)
    expected[later.pk] = ScheduleSteps(review=False, basis=True, missed=0)

    changed = sibling_plant(system)
    before = _linked_plan(system, changed, "waiting", number=811)
    after = OfficialScheduleMapping.objects.create(plant=changed, starts_on=TODAY - 2 * DAY)
    _final_day(before, 3)
    _final_day(before, 1)
    _final_day(after, 1)
    expected[changed.pk] = ScheduleSteps(review=False, basis=False, missed=2)

    assert schedule_steps(list(expected), NOW) == expected
    assert {pk: schedule_steps([pk], NOW)[pk] for pk in expected} == expected
