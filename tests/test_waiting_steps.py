from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.core.management import CommandError, call_command
from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant
from pyracast.connections.models import SiteBinding
from pyracast.incidents.candidates import review_candidate, take_back_refusal
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    OutageReferenceUnresolvedReason,
)
from pyracast.metering import official_schedules
from pyracast.metering.code_state import (
    NeedsReviewProposal,
    batched_workspace_code_readiness,
    plant_code_state,
    workspace_code_state,
)
from pyracast.metering.models import (
    EicVerification,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    LookupOutcome,
    OfficialScheduleDiscoveryError,
    OfficialScheduleMapping,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedules import confirm_official_schedule_basis
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.outage_reference_benchmark import scope_digest
from pyracast.method_forecasts.outage_runtime import record_outage_reference
from pyracast.orchestration.delivery_health import (
    DISPATCH_LAG,
    Window,
    check,
    delivery_health,
    listed,
)
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants import measurements
from pyracast.plants.approval import decide_review, resubmit_region
from pyracast.plants.events import DisconnectCause
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import (
    MeasurementBasis,
    ObservationQuality,
    Plant,
    PlantConfiguration,
    PlantEvent,
    PlantEventAction,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin import read_models
from pyracast.platform_admin.read_models import plant_list_context
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)
from pyracast.regions.operations import reject_location_change, request_location_change
from tests.support.budgets import captured_statements
from tests.support.delivery_health import AnsweringBroker, dispatched, recent_forecast
from tests.support.domain import NOW, System, declared_start
from tests.support.meter_periods import seed_activation
from tests.support.metering import disconnect
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.outage_scan import benchmark, legacy_state, reference_models_of
from tests.support.plant_operations import make_plant
from tests.support.satellite import serve_satellite, steady
from tests.support.stop_questions import RUNNING, asked_stop
from tests.support.trash_operations import sibling_plant
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)
KEY = "steps_waiting_for_platform_admin"
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
WEEKS = (date(2026, 10, 5), date(2026, 10, 12), date(2026, 10, 19))
# Measured once on PostgreSQL: the fixed statements one plan-linked plant and one gated outage
# candidate add to the report.
PLAN_STEP_STATEMENTS = 7
REFERENCE_GATE_STATEMENTS = 6

type Scenario = Callable[[System, Plant], Callable[[], None]]


def waiting_count(now: datetime = NOW) -> int:
    return delivery_health(now).counts.get(KEY, 0)


def listed_regions(now: datetime = NOW) -> list[int]:
    return sorted(listed(check(KEY), Window(now, DISPATCH_LAG)).values_list("pk", flat=True))


def schedule_link(region_id: int, fragment: str) -> str:
    return f"{reverse('admin:workspace_official_schedules', args=(region_id,))}{fragment}"


def plant_page(region_id: int, fragment: str | None = None) -> str:
    return reverse("admin:workspace_plant", args=(region_id,), fragment=fragment)


def schedule_connection(plant: Plant, system: System) -> EpiasConnectionRevision:
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=788,
        eic="40W000000000788C",
        name=plant.name,
        connected_by=system.admin,
    )
    return seed_activation(connection, NOW, code_run_start=connection.revision)


def discovery(revision: EpiasConnectionRevision, reason: str) -> ScheduleDiscoveryJob:
    return ScheduleDiscoveryJob.objects.create(
        connection_revision=revision,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=reason,
    )


def observe(
    system: System,
    plant: Plant,
    mondays: tuple[date, ...],
    *,
    hours: int = 16,
    mwh: float = 1.0,
    quality: str = ObservationQuality.VALID,
    configuration_id: int | None = None,
) -> None:
    configuration_id = configuration_id or plant.current_configuration_id
    assert configuration_id is not None
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=plant,
            configuration_id=configuration_id,
            measurement_basis="net_export",
            starts_at=datetime.combine(monday, datetime.min.time(), UTC) + (6 + index) * HOUR,
            ends_at=datetime.combine(monday, datetime.min.time(), UTC) + (7 + index) * HOUR,
            energy_mwh=mwh,
            quality=quality,
            recorded_by=system.member,
            source="tenant-entered",
        )
        for monday in mondays
        for index in range(hours)
    )


def unverified_scan(plant: Plant) -> OutageDetectionScan:
    plant.refresh_from_db()
    assert plant.current_configuration_id is not None
    scan, _ = OutageDetectionScan.objects.update_or_create(
        plant=plant,
        defaults={
            "configuration_id": plant.current_configuration_id,
            "next_scan_at": NOW,
            "data_status": DetectionDataStatus.REFERENCE_UNVERIFIED,
        },
    )
    return scan


def plan_link_review(system: System, plant: Plant) -> Callable[[], None]:
    discovery(schedule_connection(plant, system), OfficialScheduleDiscoveryError.UNMATCHED)

    def map_by_hand() -> None:
        manual_mapping(system, plant)

    return map_by_hand


def plan_basis_unconfirmed(system: System, plant: Plant) -> Callable[[], None]:
    mapping = automatic_mapping(system, plant, TODAY - 4 * DAY, NOW)
    stored_snapshot(mapping, TODAY, NOW)

    def confirm() -> None:
        confirm_official_schedule_basis(
            mapping.pk,
            actor=system.admin,
            starts_on=None,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )

    return confirm


def outage_reference_missing(system: System, plant: Plant) -> Callable[[], None]:
    observe(system, plant, WEEKS)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    if configuration.binding_id is not None:
        SiteBinding.objects.filter(pk=configuration.binding_id).update(
            settings_verification_reference=""
        )
    scan = unverified_scan(plant)
    outage_runtime.deliver_outage_detection(scan.pk)

    def record() -> None:
        plant.refresh_from_db()
        configuration = plant.current_configuration
        assert configuration is not None
        record_outage_reference(
            plant.pk,
            configuration_id=configuration.pk,
            meter_identity_id=None,
            benchmark=replace(
                benchmark(OutageReferenceSource.SOLCAST),
                scope_sha256=scope_digest(plant.pk, configuration.pk, None),
                reference_models=reference_models_of(configuration),
            ),
            now=NOW,
        )

    return record


def plant_code_unresolved(system: System, plant: Plant) -> Callable[[], None]:
    lookup = PlantCodeProposal.objects.create(
        plant=plant,
        eic="48W0000000001234",
        available_at=NOW,
        outcome=LookupOutcome.NOT_FOUND,
    )

    def match() -> None:
        PlantCodeProposal.objects.filter(pk=lookup.pk).update(
            outcome=LookupOutcome.MATCHED,
            provider_plant_id=7,
            epias_name="Solar plant",
            offer_realtime_id=7,
            offer_registered_name="Solar plant",
        )

    return match


def readings_missing(system: System, plant: Plant) -> Callable[[], None]:
    card = asked_stop(plant, NOW - timedelta(days=1, hours=3), NOW - timedelta(days=1))
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    review_candidate(*scope, candidate_id=card.pk, expected_revision=1, decision=RUNNING)

    def take_back() -> None:
        take_back_refusal(*scope, candidate_id=card.pk, expected_revision=2)

    return take_back


def plant_review(system: System, plant: Plant) -> Callable[[], None]:
    regions = Region.objects.filter(pk=plant.region_id)
    regions.update(status=RegionStatus.PENDING)

    def approve() -> None:
        regions.update(status=RegionStatus.APPROVED)

    return approve


def location_change_review(system: System, plant: Plant) -> Callable[[], None]:
    change = request_location_change(
        Member(system.member),
        plant.region_id,
        system.tenant.pk,
        expected_revision=plant.region.revision,
        latitude=41,
        longitude=30,
    )

    def reject() -> None:
        reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)

    return reject


SCENARIOS: dict[str, tuple[Scenario, str, Callable[[int], str]]] = {
    "plant_review": (plant_review, "Review the plant", plant_page),
    "location_change_review": (
        location_change_review,
        "Review the location change",
        lambda region: plant_page(region, "location-title"),
    ),
    "plan_link_review": (
        plan_link_review,
        "Review the plant and units",
        lambda region: schedule_link(region, "?advanced=1#catalog-title"),
    ),
    "plan_basis_unconfirmed": (
        plan_basis_unconfirmed,
        "Confirm what the plan measures",
        lambda region: schedule_link(region, "#basis-title"),
    ),
    "outage_reference_missing": (
        outage_reference_missing,
        "Check the outage reference connection",
        plant_page,
    ),
    "plant_code_unresolved": (
        plant_code_unresolved,
        "Check the plant code",
        lambda region: plant_page(region, "production-data-title"),
    ),
    "readings_missing": (
        readings_missing,
        "Find the missing production readings",
        lambda region: plant_page(region, "production-data-title"),
    ),
}


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    return system, plant


def other_workspace_plant(system: System) -> Plant:
    other = sibling_plant(system)
    Region.objects.filter(pk=other.region_id).update(tenant=Tenant.objects.create(name="Other"))
    return other


def actions(region_id: int) -> list[tuple[str, str]]:
    (summary,) = [row for row in plant_list_context("", "", "1", KEY)["plants"]]
    assert summary.id == region_id
    return [(action.label, action.url) for action in summary.issue_actions]


@pytest.mark.parametrize("reason", sorted(SCENARIOS))
def test_the_count_the_listed_plants_and_their_action_links_agree_for_each_step(
    plant: tuple[System, Plant], reason: str
) -> None:
    system, waiting = plant
    other_workspace_plant(system)
    scenario, label, url = SCENARIOS[reason]
    scenario(system, waiting)

    assert waiting_count() == 1
    assert listed_regions() == [waiting.region_id]
    assert actions(waiting.region_id) == [(label, url(waiting.region_id))]


def test_a_plant_with_two_steps_counts_once_and_shows_both_links_in_step_order(
    plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, waiting = plant
    plant_code_unresolved(system, waiting)
    outage_reference_missing(system, waiting)
    decided: list[int] = []
    decide = read_models.__dict__.get("waiting_steps")

    def spy(now: datetime, **kwargs: Any) -> Any:
        decided.append(1)
        assert decide is not None
        return decide(now, **kwargs)

    monkeypatch.setattr(read_models, "waiting_steps", spy, raising=False)

    assert waiting_count() == 1
    assert actions(waiting.region_id) == [
        ("Check the outage reference connection", plant_page(waiting.region_id)),
        ("Check the plant code", plant_page(waiting.region_id, "production-data-title")),
    ]
    assert decided == [1]


@pytest.mark.parametrize("case", ["closed_period", "manual_over_automatic"])
def test_a_plan_link_that_needs_nobody_raises_no_step(
    plant: tuple[System, Plant], case: str
) -> None:
    system, linked = plant
    mapping = automatic_mapping(system, linked, TODAY - 30 * DAY, NOW)
    if case == "closed_period":
        OfficialScheduleMapping.objects.filter(pk=mapping.pk).update(ends_before=TODAY - 20 * DAY)
    else:
        assert mapping.connection_revision is not None
        discovery(mapping.connection_revision, OfficialScheduleDiscoveryError.UNMATCHED)
        manual_mapping(system, linked)

    assert check(KEY).scope == "sites"
    assert waiting_count() == 0


@pytest.mark.parametrize("reason", sorted(SCENARIOS))
def test_each_step_clears_at_the_next_report_after_the_person_acts(
    plant: tuple[System, Plant], reason: str
) -> None:
    system, waiting = plant
    act = SCENARIOS[reason][0](system, waiting)
    assert waiting_count() == 1

    act()

    assert waiting_count() == 0
    assert KEY in delivery_health(NOW).counts


def exit_failed() -> bool:
    try:
        call_command("check_delivery_health")
    except CommandError:
        return True
    return False


def test_the_health_command_fails_while_a_step_waits_and_passes_after(
    plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, waiting = plant
    recent_forecast(system, NOW)
    monkeypatch.setattr("pyracast.background.broker.make_broker", AnsweringBroker)
    dispatched(NOW)
    act = plant_code_unresolved(system, waiting)

    assert exit_failed() is True
    assert delivery_health(NOW).alarms == {KEY: 1}
    act()
    assert exit_failed() is False


def missed_plan_day(system: System, plant: Plant) -> None:
    from pyracast.metering.models import EpiasJobError, OfficialScheduleJob

    mapping = automatic_mapping(system, plant, TODAY - 4 * DAY, NOW)
    confirm_official_schedule_basis(
        mapping.pk,
        actor=system.admin,
        starts_on=None,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - DAY,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.PROVIDER_FAILURE,
    )


def manual_hold(system: System, plant: Plant) -> None:
    from tests.support.metering import connect

    connect(plant, system.admin)
    disconnect(plant, system.admin)


def discovery_waiting_for_access(system: System, plant: Plant) -> None:
    revision = schedule_connection(plant, system)
    ScheduleDiscoveryJob.objects.create(
        connection_revision=revision,
        available_at=NOW,
        status=EpiasJobStatus.PENDING,
        last_error=OfficialScheduleDiscoveryError.CREDENTIALS_UNAVAILABLE,
    )


def site_without_plant(system: System, plant: Plant) -> None:
    Region.objects.create(
        tenant=system.tenant, name="Unfinished", latitude=39, longitude=32, timezone="UTC"
    )


def automatic_calibration(system: System, plant: Plant) -> None:
    PlantEvent.objects.create(
        plant=plant,
        actor=None,
        action=PlantEventAction.CALIBRATION_AUTOMATIC_SKIPPED,
        details={},
    )


@pytest.mark.parametrize(
    "state",
    [
        missed_plan_day,
        manual_hold,
        discovery_waiting_for_access,
        site_without_plant,
        automatic_calibration,
    ],
)
def test_states_outside_the_class_raise_no_step(
    plant: tuple[System, Plant], state: Callable[[System, Plant], None]
) -> None:
    state(*plant)

    assert waiting_count() == 0


def test_a_plant_in_review_waits_only_for_its_review(plant: tuple[System, Plant]) -> None:
    system, waiting = plant
    plant_review(system, waiting)
    plant_code_unresolved(system, waiting)

    assert waiting_steps(NOW) == {waiting.region_id: (WaitingStep.PLANT_REVIEW,)}


def test_approvals_are_listed_with_the_time_they_were_sent(
    plant: tuple[System, Plant],
) -> None:
    system, waiting = plant

    def since() -> list[datetime | None]:
        (summary,) = plant_list_context("", "", "1", KEY)["plants"]
        return [action.since for action in summary.issue_actions]

    location_change_review(system, waiting)
    change = RegionLocationChangeRequest.objects.get()
    assert since() == [change.created_at]
    reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)

    regions = Region.objects.filter(pk=waiting.region_id)
    regions.update(status=RegionStatus.PENDING)
    assert since() == [regions.get().created_at]

    decide_review(system.admin, waiting.region_id, "reject", reason="Wrong panel power")
    assert waiting_count() == 0
    resubmit_region(
        Member(system.member),
        system.tenant.pk,
        waiting.region_id,
        expected_revision=regions.get().revision,
    )
    resubmitted = AuditEvent.objects.get(action=AuditAction.REGION_RESUBMITTED).created_at
    assert since() == [resubmitted]


def test_a_stopped_weather_history_keeps_its_own_alarm_and_raises_no_step(
    plant: tuple[System, Plant],
) -> None:
    weather_feed(plant[1], "stopped")

    counts = delivery_health(NOW).counts

    assert counts["weather_history_stopped"] == 1
    assert counts.get(KEY, 0) == 0


def gate(system: System, plant: Plant, **observed: Any) -> int:
    observe(system, plant, **observed)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    if configuration.binding_id is not None:
        SiteBinding.objects.filter(pk=configuration.binding_id).update(
            settings_verification_reference=""
        )
    scan = unverified_scan(plant)
    outage_runtime.deliver_outage_detection(scan.pk)
    return waiting_count()


@pytest.mark.parametrize(
    ("observed", "steps"),
    [
        ({"mondays": WEEKS}, 1),
        ({"mondays": WEEKS[:2], "hours": 24}, 0),
        ({"mondays": WEEKS, "hours": 15}, 0),
        ({"mondays": WEEKS, "mwh": 0.0}, 0),
        ({"mondays": WEEKS, "quality": ObservationQuality.INVALID}, 0),
    ],
    ids=["enough", "two_weeks", "too_few_hours", "zero_energy", "invalid_quality"],
)
def test_the_outage_step_waits_for_measured_production_a_benchmark_could_use(
    plant: tuple[System, Plant], observed: dict[str, Any], steps: int
) -> None:
    assert gate(*plant, **observed) == steps


def test_hours_with_a_gap_do_not_count_toward_the_outage_evidence(
    plant: tuple[System, Plant],
) -> None:
    system, waiting = plant
    observe(system, waiting, WEEKS[:2])
    third = datetime.combine(WEEKS[2], datetime.min.time(), UTC)
    assert waiting.current_configuration_id is not None
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=waiting,
            configuration_id=waiting.current_configuration_id,
            measurement_basis="net_export",
            starts_at=third + (6 + index) * HOUR,
            ends_at=third + (6 + index) * HOUR + timedelta(minutes=30),
            energy_mwh=1.0,
            recorded_by=system.member,
            source="tenant-entered",
        )
        for index in range(16)
    )
    scan = unverified_scan(waiting)
    outage_runtime.deliver_outage_detection(scan.pk)

    assert waiting_count() == 0


def test_a_new_configuration_alarms_at_once_on_production_stored_under_it_before_it_began(
    plant: tuple[System, Plant],
) -> None:
    from pyracast.metering.models import EpiasCollectionJob, MeterSubscription

    system, waiting = plant
    schedule_connection(waiting, system)
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        waiting.pk,
        PlantParameters(
            production_start=declared_start(waiting) - timedelta(days=1),
            name="Plant",
        ),
    )
    MeterSubscription.objects.filter(plant=revised).update(active=False)
    EpiasCollectionJob.objects.filter(plant=revised).delete()
    configuration = revised.current_configuration
    assert configuration is not None
    assert configuration.revision == 2
    observe(system, revised, WEEKS, configuration_id=configuration.pk)

    assert gate(system, revised, mondays=()) == 1


def test_a_replacement_meter_counts_only_hours_from_its_first_full_day(
    plant: tuple[System, Plant],
) -> None:
    system, waiting = plant
    revision = schedule_connection(waiting, system)
    connection = revision.connection
    connection.revision = 2
    connection.provider_plant_id += 1
    connection.save(update_fields=("revision", "provider_plant_id"))
    seed_activation(connection, datetime(2026, 10, 13, 10, tzinfo=UTC))

    assert gate(system, waiting, mondays=WEEKS) == 0
    assert gate(system, waiting, mondays=(date(2026, 10, 26), date(2026, 11, 2))) == 1


def test_a_plant_whose_first_evidence_day_is_today_reads_no_production(
    plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, waiting = plant
    SiteBinding.objects.filter(pk=system.binding.pk).update(installation_date=TODAY + DAY)
    read: list[object] = []

    def spy(*arguments: Any, **options: Any) -> Any:
        read.append(arguments)
        return select_measurements(*arguments, **options)

    monkeypatch.setattr(measurements, "select_measurements", spy)

    assert gate(system, waiting, mondays=WEEKS) == 0
    assert read == []


def test_a_plant_without_measured_production_never_raises_the_outage_step(
    plant: tuple[System, Plant],
) -> None:
    assert gate(*plant, mondays=()) == 0


def test_a_scan_of_an_earlier_configuration_raises_no_step(
    plant: tuple[System, Plant],
) -> None:
    system, waiting = plant
    observe(system, waiting, WEEKS)
    scan = unverified_scan(waiting)
    outage_runtime.deliver_outage_detection(scan.pk)
    earlier = PlantConfiguration.objects.create(
        **{
            field.attname: getattr(waiting.current_configuration, field.attname)
            for field in PlantConfiguration._meta.concrete_fields
            if field.name not in ("id", "revision", "created_at")
        },
        revision=9,
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        configuration=earlier, reference_unresolved_configuration=earlier
    )

    assert waiting_count() == 0


def report_statements() -> int:
    delivery_health(NOW)
    with captured_statements() as statements:
        delivery_health(NOW)
    return len(statements)


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_each_plan_linked_plant_and_outage_candidate_adds_a_fixed_number_of_statements(
    plant: tuple[System, Plant],
) -> None:
    system, first = plant
    second = sibling_plant(system)
    assert KEY in delivery_health(NOW).counts
    none = report_statements()
    plan_basis_unconfirmed(system, first)
    one = report_statements()
    mapping = automatic_mapping(
        system, second, TODAY - 4 * DAY, NOW, provider_plant_id=789, plant_eic="40W000000000789A"
    )
    stored_snapshot(mapping, TODAY, NOW)
    two = report_statements()

    assert two - one == one - none <= PLAN_STEP_STATEMENTS

    outage_reference_missing(system, first)
    one_candidate = report_statements()
    outage_reference_missing(system, second)
    two_candidates = report_statements()

    assert two_candidates - one_candidate == one_candidate - two <= REFERENCE_GATE_STATEMENTS
    assert waiting_count() == 2


def test_a_plant_whose_reference_compared_other_series_shows_the_reference_step(
    plant: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    system, waiting = plant
    observe(system, waiting, WEEKS)
    configuration = waiting.current_configuration
    assert configuration is not None
    OutageReferenceDecision.objects.create(
        configuration=configuration, source=OutageReferenceSource.SATELLITE, evidence={}
    )
    scan = OutageDetectionScan.objects.create(
        plant=waiting,
        configuration=configuration,
        next_scan_at=NOW,
        checkpoint={
            "detector": legacy_state(OutageReferenceSource.SATELLITE),
            "meter_identity": None,
        },
    )
    serve_satellite(monkeypatch, settings, steady(600, 650))

    outage_runtime.deliver_outage_detection(scan.pk)

    assert WaitingStep.OUTAGE_REFERENCE_MISSING in waiting_steps(NOW).get(waiting.region_id, ())


def test_outage_reference_advisory_vs_actionable_split_and_prompt_clearing(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    from decimal import Decimal

    from django.utils import timezone

    from pyracast.accounts.models import OutboundMail
    from pyracast.hosted_weather.models import WeatherService
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.models import MountingType
    from tests.support.outage_reference import (
        cycle_outage_until,
        day_range,
        drain_outage_queue,
        make_bound_plant,
        make_unbound_plant,
        midday,
        seed_satellite_matched_production,
    )

    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))

    # 1. Out-of-area plant (Tokyo): 0 calls, advisory only, customer sees reference_unverified.
    out_of_area = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="area-out",
    )
    PlantConfiguration.objects.filter(pk=out_of_area.configuration.pk).update(
        latitude=35.6762, longitude=139.6503
    )
    seed_satellite_matched_production(out_of_area, days, ghi_wm2=600.0, recorded_at=approved_at)
    area_reqs: list[Any] = []
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0), area_reqs)
    drain_outage_queue(monkeypatch, now)
    assert area_reqs == []
    area_scan = OutageDetectionScan.objects.get(plant=out_of_area.plant)
    assert (
        area_scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_AREA_UNSUPPORTED
    )
    OutboundMail.objects.all().delete()
    report = delivery_health(now)
    assert report.counts["outage_reference_unresolved"] == 1
    assert report.counts["steps_waiting_for_platform_admin"] == 0
    assert report.alarms == {}
    assert out_of_area.client.get(out_of_area.candidates_url).json()["data_status"] == (
        DetectionDataStatus.REFERENCE_UNVERIFIED
    )

    # 2. Bound plant: fixing a broken binding while Solcast wait holds clears
    #    paired_reference_unavailable on the next claim.
    bound = make_bound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        label="bound-clear",
    )
    seed_satellite_matched_production(bound, days, ghi_wm2=600.0, recorded_at=approved_at)
    assert bound.binding is not None
    SiteBinding.objects.filter(pk=bound.binding.pk).update(settings_verification_reference="")
    drain_outage_queue(monkeypatch, now)
    assert WaitingStep.OUTAGE_REFERENCE_MISSING in waiting_steps(now).get(bound.region.pk, ())
    assert actions(bound.region.pk) == [
        ("Check the outage reference connection", plant_page(bound.region.pk))
    ]
    # Fix binding with 0 Solcast snapshots -> Solcast wait clears paired_reference_unavailable.
    SiteBinding.objects.filter(pk=bound.binding.pk).update(
        settings_verification_reference="fixed-ref"
    )
    OutageDetectionScan.objects.filter(plant=bound.plant).update(
        next_scan_at=now + timedelta(minutes=1)
    )
    drain_outage_queue(monkeypatch, now + timedelta(minutes=1))
    assert WaitingStep.OUTAGE_REFERENCE_MISSING not in waiting_steps(
        now + timedelta(minutes=1)
    ).get(bound.region.pk, ())
    assert OutageDetectionScan.objects.get(plant=bound.plant).reference_unresolved_reason == ""

    # 3. Satellite blocker overwriting standing rule refusal: fixing satellite access
    #    clears the blocker even under the daily cap, then scoring recomputes the refusal.
    refused = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="sat-override",
    )
    seed_satellite_matched_production(
        refused,
        days,
        ghi_wm2=400.0,
        ratio_for_day=lambda d, _i: 0.80 if d <= date(2026, 6, 14) else 0.50,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    _, after_refusal = cycle_outage_until(
        monkeypatch,
        now,
        lambda: bool(
            getattr(
                OutageDetectionScan.objects.filter(plant=refused.plant).first(),
                "reference_unresolved_reason",
                "",
            )
        ),
        max_cycles=15,
    )
    ref_scan = OutageDetectionScan.objects.get(plant=refused.plant)
    assert (
        ref_scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED
    )
    # Add a new day so gathering is needed, and clear unverified_opening_weight so the
    # actionable blocker overwrites the rule refusal.
    next_day = date(2026, 7, 11)
    seed_satellite_matched_production(
        refused, [next_day], ghi_wm2=400.0, ratio_for_day=0.50, recorded_at=after_refusal
    )
    paid = WeatherService.objects.get(mode=Mode.PAID)
    WeatherService.objects.filter(pk=paid.pk).update(unverified_opening_weight=None)
    t_block = midday(date(2026, 7, 12))
    drain_outage_queue(monkeypatch, t_block)
    ref_scan.refresh_from_db()
    assert (
        ref_scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )
    assert actions(refused.region.pk) == [
        (
            "Check satellite weather access",
            reverse("admin:workspace_settings", fragment="weather-history"),
        )
    ]

    # Fix satellite access at daily cap (40) -> clears satellite_access_unavailable on next claim.
    WeatherService.objects.filter(pk=paid.pk).update(unverified_opening_weight=Decimal("100000"))
    OutageDetectionScan.objects.filter(pk=ref_scan.pk).update(
        satellite_attempt_day=t_block.astimezone(UTC).date(),
        satellite_attempts=40,
        next_scan_at=t_block + timedelta(minutes=1),
    )
    monkeypatch.setattr(timezone, "now", lambda: t_block + timedelta(minutes=1))
    drain_outage_queue(monkeypatch, t_block + timedelta(minutes=1))
    ref_scan.refresh_from_db()
    assert ref_scan.reference_unresolved_reason == ""
    assert WaitingStep.OUTAGE_REFERENCE_MISSING not in waiting_steps(
        t_block + timedelta(minutes=1)
    ).get(refused.region.pk, ())

    # Next UTC day gathers the missing day and recomputes the standing rule refusal!
    t_next = midday(date(2026, 7, 13))
    cycle_outage_until(
        monkeypatch,
        t_next,
        lambda: bool(OutageDetectionScan.objects.get(pk=ref_scan.pk).reference_unresolved_reason),
        max_cycles=10,
    )
    ref_scan.refresh_from_db()
    assert (
        ref_scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED
    )


def _p15_make_revision(connection: EpiasConnection) -> EpiasConnectionRevision:
    return seed_activation(connection, NOW, code_run_start=connection.revision)


def test_review_steps_follow_local_identity_even_with_another_reader(
    plant: tuple[System, Plant],
) -> None:
    system, waiting = plant
    other = other_workspace_plant(system)
    code_a = "40W0000000000014"
    code_b = "40W000000000123R"
    code_c = "40W000000000788C"

    other_conn = EpiasConnection.objects.create(
        plant=other,
        provider_plant_id=71,
        eic=code_a,
        name="Alpha Solar",
        enabled=True,
        connected_by=system.admin,
    )
    _p15_make_revision(other_conn)
    prop = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_a,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=71,
        epias_name="Alpha Solar",
        offer_realtime_id=71,
        offer_registered_name="Alpha Solar",
    )

    assert WaitingStep.PLANT_CODE_UNRESOLVED not in waiting_steps(NOW).get(waiting.region_id, ())
    assert waiting_count() == 0
    assert listed_regions() == []
    assert not read_models.waiting_step_actions(NOW).get(waiting.region_id)

    EpiasConnection.objects.filter(pk=other_conn.pk).update(enabled=False, reconnect_required=False)
    other_prop = PlantCodeProposal.objects.create(
        plant=other,
        available_at=NOW,
        eic=code_a,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=71,
        epias_name="Alpha Solar",
        offer_realtime_id=71,
        offer_registered_name="Alpha Solar",
    )
    assert listed_regions() == []
    assert waiting_count() == 0

    PlantCodeProposal.objects.filter(pk=other_prop.pk).update(
        retired_at=NOW, resolution="withdrawn"
    )
    assert listed_regions() == []
    assert waiting_count() == 0

    PlantCodeProposal.objects.filter(pk=prop.pk).update(retired_at=NOW, resolution="withdrawn")
    unnamed = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_b,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=82,
        epias_name="",
    )
    assert listed_regions() == [waiting.region_id]
    ver = EicVerification.objects.create(
        lookup=unnamed,
        action="connect",
        expected_eic=code_b,
        provider_plant_id=82,
        operator=system.admin,
        requested_at=NOW,
    )
    assert waiting_count() == 0
    assert listed_regions() == []
    ver.delete()
    PlantCodeProposal.objects.filter(pk=unnamed.pk).update(retired_at=NOW, resolution="withdrawn")

    w_conn = EpiasConnection.objects.create(
        plant=waiting,
        provider_plant_id=82,
        eic=code_b,
        name="Beta Solar",
        enabled=True,
        connected_by=system.admin,
    )
    _p15_make_revision(w_conn)
    differs = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_b,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=182,
        epias_name="Beta Solar",
        offer_realtime_id=182,
        offer_registered_name="Beta Solar",
        manual_only=True,
    )
    assert listed_regions() == [waiting.region_id]
    assert waiting_count() == 1
    PlantCodeProposal.objects.filter(pk=differs.pk).update(
        retired_at=NOW, resolution="connected", connected_revision=2
    )
    assert waiting_count() == 0
    assert listed_regions() == []

    EpiasConnection.objects.filter(pk=w_conn.pk).update(enabled=False, reconnect_required=False)
    acc_prop = PlantCodeProposal.objects.create(
        plant=waiting,
        available_at=NOW,
        eic=code_c,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=93,
        epias_name="Gamma Solar",
        offer_realtime_id=93,
        offer_registered_name="Gamma Solar",
        accepted_eic=code_c,
        accepted_realtime_id=93,
        accepted_registered_name="Gamma Solar",
        accepted_by=system.member,
        accepted_at=NOW,
        accepted_origin="workspace",
        accepted_version="a" * 64,
    )
    assert waiting_count() == 0
    EpiasConnection.objects.filter(pk=other_conn.pk).update(
        eic=code_c, provider_plant_id=93, enabled=True
    )
    assert listed_regions() == []
    assert waiting_count() == 0
    assert not read_models.waiting_step_actions(NOW).get(waiting.region_id)
    PlantCodeProposal.objects.filter(pk=acc_prop.pk).update(retired_at=NOW, resolution="withdrawn")
    assert waiting_count() == 0


def _matched_code(plant: Plant) -> PlantCodeProposal:
    return PlantCodeProposal.objects.create(
        plant=plant,
        eic="40W0000000000014",
        available_at=NOW,
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=71,
        epias_name="Alpha Solar",
        offer_realtime_id=71,
        offer_registered_name="Alpha Solar",
    )


def _review_case(system: System, plant: Plant, case: str) -> PlantCodeProposal:
    proposal = _matched_code(plant)
    if case == "proposal":
        _matched_code(other_workspace_plant(system))
    elif case in ("former", "owner", "held", "identity", "settlement", "stopped"):
        local = case in ("identity", "settlement", "stopped")
        link = EpiasConnection.objects.create(
            plant=plant if local else other_workspace_plant(system),
            eic=proposal.eic,
            name=proposal.epias_name,
            provider_plant_id=72 if case == "identity" else 71,
            settlement_plant_id=42,
            enabled=case in ("owner", "identity", "settlement"),
            reconnect_required=case in ("held", "stopped"),
            disconnect_cause=DisconnectCause.OPERATOR if case in ("held", "stopped") else "",
            connected_by=system.admin,
        )
        _p15_make_revision(link)
        if case == "settlement":
            proposal.offer_settlement_id = proposal.settlement_plant_id = 43
    elif case in ("empty", "spaces", "tabs", "controls", "no_offer"):
        if case != "no_offer":
            proposal.epias_name = {
                "empty": "",
                "spaces": "   ",
                "tabs": "\t\n",
                "controls": "\r\v\f",
            }[case]
        proposal.offer_realtime_id = None
        proposal.offer_registered_name = ""
    elif case == "offer_id":
        proposal.offer_realtime_id = 72
    elif case == "offer_name":
        proposal.offer_registered_name = "Other"
    elif case == "offer_settlement":
        proposal.offer_settlement_id = 43
    elif case == "missing_pin":
        proposal.settlement_plant_id = 43
    elif case in ("not_found", "manual_missing", "ambiguous", "pending"):
        proposal.outcome = "not_found" if case == "manual_missing" else case
        proposal.manual_only = case == "manual_missing"
        proposal.epias_name = ""
        proposal.provider_plant_id = None
    elif case == "manual_failure":
        proposal.manual_error = "epias_provider_failure"
    elif case == "manual":
        proposal.manual_only = True
    elif case == "verified":
        proposal.operator_verified = True
    elif case == "error":
        proposal.manual_error = "identity_mismatch"
    elif case == "verification":
        EicVerification.objects.create(
            lookup=proposal,
            action="connect",
            expected_eic=proposal.eic,
            provider_plant_id=71,
            operator=system.admin,
            requested_at=NOW,
        )
    else:
        assert case == "clean"
    proposal.save()
    return proposal


@pytest.mark.parametrize(
    ("case", "state"),
    [
        ("clean", "found"),
        ("proposal", "found"),
        ("former", "found"),
        ("owner", "found"),
        ("held", "found"),
        ("empty", "needs_review"),
        ("spaces", "needs_review"),
        ("tabs", "needs_review"),
        ("controls", "needs_review"),
        ("identity", "needs_review"),
        ("settlement", "needs_review"),
        ("no_offer", "needs_review"),
        ("offer_id", "needs_review"),
        ("offer_name", "needs_review"),
        ("offer_settlement", "needs_review"),
        ("missing_pin", "needs_review"),
        ("stopped", "needs_review"),
        ("verified", "needs_review"),
        ("manual", "needs_review"),
        ("error", "needs_review"),
        ("not_found", "not_found"),
        ("manual_missing", "needs_review"),
        ("ambiguous", "needs_review"),
        ("manual_failure", "needs_review"),
        ("pending", "checking"),
        ("verification", "checking"),
    ],
)
def test_unresolved_code_consumers_follow_the_same_decision(
    plant: tuple[System, Plant], case: str, state: str
) -> None:
    system, target = plant
    proposal = _review_case(system, target, case)
    target.refresh_from_db()
    assert target.region.status == RegionStatus.APPROVED
    assert target.region.deleted_at is None
    assert plant_code_state(target).proposal.state == state
    visible = workspace_code_state(target).proposal
    assert visible.state == state
    if case in ("empty", "spaces", "tabs", "controls", "settlement"):
        assert isinstance(visible, NeedsReviewProposal)
        assert visible.review_reason == ("identity_differs" if case == "settlement" else "unnamed")
    ready = batched_workspace_code_readiness([target], [target.pk])
    assert ready[target.pk].proposal_state == state
    alarm = state in ("needs_review", "not_found")
    proposals = PlantCodeProposal.objects.open()
    assert list(proposals.needs_review()) == ([proposal] if alarm else [])
    attention = read_models._production_attention(proposals)
    expected = plant_page(target.region_id, "production-data-title")
    assert [item.review_url for item in attention] == ([expected] if alarm else [])
    if case == "not_found":
        assert attention[0].reason == "EIC not found"
    assert waiting_steps(NOW) == (
        {target.region_id: (WaitingStep.PLANT_CODE_UNRESOLVED,)} if alarm else {}
    )
    assert waiting_count() == int(alarm)
    assert listed_regions() == ([target.region_id] if alarm else [])
    links = read_models.waiting_step_actions(NOW).get(target.region_id, ())
    assert [(link.label, link.url) for link in links] == (
        [("Check the plant code", expected)] if alarm else []
    )


@pytest.mark.parametrize("drift", ["id", "name", "settlement", "lost_settlement"])
def test_only_contradictory_acceptance_evidence_requires_review(
    plant: tuple[System, Plant], drift: str
) -> None:
    system, target = plant
    row = _matched_code(target)
    row.accepted_by = system.member
    row.accepted_at = NOW
    row.accepted_origin = "workspace"
    row.accepted_version = "a" * 64
    row.accepted_eic = row.eic
    row.accepted_realtime_id = 71
    row.accepted_registered_name = "Alpha Solar"
    row.offer_settlement_id = row.settlement_plant_id = 42
    row.save()
    assert workspace_code_state(target).proposal.state == "accepted"
    assert waiting_count() == 0

    if drift == "id":
        row.accepted_realtime_id = 72
    elif drift == "name":
        row.accepted_registered_name = "Other"
    else:
        row.accepted_settlement_id = 43
        if drift == "lost_settlement":
            row.offer_settlement_id = row.settlement_plant_id = None
    row.save()
    assert workspace_code_state(target).proposal.state == "needs_review"
    assert waiting_steps(NOW) == {target.region_id: (WaitingStep.PLANT_CODE_UNRESOLVED,)}
    assert waiting_count() == 1


@pytest.mark.parametrize(
    ("case", "count"), [("proposal", 0), ("former", 0), ("owner", 0), ("spaces", 1)]
)
def test_only_an_unresolved_code_adds_a_waiting_plant(
    plant: tuple[System, Plant], case: str, count: int
) -> None:
    system, target = plant
    _review_case(system, target, case)
    assert waiting_count() == count
    assert listed_regions() == [target.region_id] * count
    assert (
        WaitingStep.PLANT_CODE_UNRESOLVED in waiting_steps(NOW).get(target.region_id, ())
    ) == bool(count)
