"""Past-day estimates follow what a person corrected in the plant's records."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from django.core import mail
from django.db.models import QuerySet

from pyracast.accounts.authorization import Member as Operator
from pyracast.forecasts.models import CollectionJob
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import (
    PRODUCTION_DAYS_NEEDED,
    read_selection,
    retrospective_page,
    selection_preview,
)
from pyracast.method_forecasts.retrospective_runtime import (
    compute_retrospective,
    deliver_retrospective_unit,
)
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.issued_forecasts import issue_at_current_basis
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ProductionChange, change_production
from tests.support.concurrency import committed_elsewhere
from tests.support.meter_periods import Meter
from tests.support.metering import connect
from tests.support.method_issues import (
    capacity_of,
    count_stations,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
)
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.provisional_measurements import acquisition
from tests.support.retrospective import DAY, NOW, held_issue
from tests.test_retrospective_missing_days import (
    LAST,
    PRODUCTION_FROM,
    QUALIFYING,
    deliver,
    planned_days,
    plans_nothing,
    production_arrives,
    weather_arrives,
)
from tests.test_retrospective_missing_days import site as site
from tests.test_retrospective_recompute import manual, save_estimate, training
from tests.test_retrospective_recompute import site as calculated_site

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = HOUR / 60
calculated = calculated_site


def readings(site: Morning, day: date) -> QuerySet[ProductionObservation]:
    start, end = local_day_bounds(day, site.system.region.timezone)
    return ProductionObservation.objects.filter(
        plant=site.plant, is_current=True, starts_at__gte=start, starts_at__lt=end
    )


def correct(site: Morning, day: date, energy: int) -> None:
    configuration = site.plant.current_configuration
    assert configuration is not None
    change_production(
        Operator(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        configuration_id=configuration.pk,
        unit="MWh",
        changes=[
            ProductionChange(
                row.starts_at, row.ends_at, row.pk, "set", Decimal(energy), source=row.source
            )
            for row in readings(site, day)
        ],
    )


def filled(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    assert {outcome for _, outcome, _ in deliver(site)} == {"computed"}
    site.now += HOUR


def offered(site: Morning) -> int:
    site.plant.refresh_from_db()
    selection = read_selection(site.plant, site.now)
    assert selection is not None
    return selection_preview(selection, QUALIFYING[-1], LAST).to_calculate


def correct_meter_point(site: Morning) -> None:
    configuration = site.plant.current_configuration
    assert configuration is not None
    revise_plant(
        Operator(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        PlantParameters(
            name=site.plant.name,
            production_start=configuration.production_start,
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    site.plant.refresh_from_db()


def inverters_at_the_export_limit(site: Morning) -> None:
    rows = capacity_rows(capacity_of(site.plant))
    enrol_capacity(
        site.plant,
        site.system.admin,
        site.now,
        tuple(replace(row, inverter_capacity_mw=row.export_limit_mw) for row in rows),
    )


def test_corrected_production_changes_the_estimate_as_if_calculated_now(
    calculated: Morning,
) -> None:
    site = calculated
    training(site, DAY - 75 * STEP, DAY)
    old = save_estimate(site, DAY)
    site.now += STEP
    for offset in range(1, 76):
        correct(site, DAY - offset * STEP, 6)
    [right] = compute_retrospective(
        site.plant, site.facts, capacity_of(site.plant), old.slot_at, site.now, lambda: 0
    ).rows
    energies = [row.payloads["60"]["energy_mwh"] for row in (old, right) if row.payloads]
    assert energies[1] < 0.8 * energies[0]
    site.now += HOUR
    assert planned_days(site) == [DAY]
    assert deliver(site) == [(DAY, "replaced", "")]
    renewed = MethodIssue.objects.get(origin="retrospective").payloads
    assert renewed is not None
    assert renewed["60"]["energy_mwh"] == pytest.approx(energies[1])
    plans_nothing(site)
    assert mail.outbox == []


def test_corrections_wait_until_the_records_have_rested(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 11)
    assert offered(site) == 3
    page = retrospective_page(site.system.region.pk, site.now)
    assert page is not None
    assert page.default_days is not None
    site.now += HOUR - MINUTE
    plans_nothing(site)
    correct(site, PRODUCTION_FROM + STEP, 11)
    site.now += HOUR - MINUTE
    plans_nothing(site)
    site.now += MINUTE
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    assert offered(site) == 0
    plans_nothing(site)


def test_only_estimates_that_learnt_from_the_corrected_day_are_renewed(site: Morning) -> None:
    filled(site)
    # The estimate of a day reads production up to two days before it.
    correct(site, LAST - STEP, 11)
    site.now += HOUR
    plans_nothing(site)
    correct(site, LAST - 2 * STEP, 11)
    site.now += HOUR
    assert planned_days(site) == [LAST]


def test_withdrawn_production_renews_the_estimates(site: Morning) -> None:
    production_arrives(site, first=PRODUCTION_FROM - STEP, last=PRODUCTION_FROM)
    filled(site)
    for row in readings(site, PRODUCTION_FROM):
        ProductionObservation.objects.filter(pk=row.pk).update(is_current=False)
        row.pk, row.supersedes_id, row.is_reverted = None, row.pk, True
        row.save(force_insert=True)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING


def test_a_file_sent_again_and_market_readings_renew_nothing(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 12)
    connection = connect(site.plant, site.system.admin, Meter())
    site.plant.refresh_from_db()
    configuration = site.plant.current_configuration
    assert configuration is not None
    for kind in ("realtime_generation", "settlement_injection"):
        acquisition(
            (configuration, connection),
            kind,
            day=PRODUCTION_FROM,
            collected_at=site.now,
            available_at=site.now,
        )
    site.now += HOUR
    assert offered(site) == 0
    plans_nothing(site)


def test_a_correction_during_the_pass_is_followed_too(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 11)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    first = RetrospectiveRequest.objects.latest("pk")

    def edit() -> None:
        site.now += MINUTE
        committed_elsewhere(lambda: correct(site, PRODUCTION_FROM, 10))

    fake_version(site.monkeypatch, before_return=edit)
    running = first.units.get(target_date=LAST)
    deliver_retrospective_unit(running.pk)
    fake_version(site.monkeypatch)
    reconcile(site.now)
    first.refresh_from_db()
    assert first.status == "finished"
    assert set(first.units.values_list("outcome", "reason")) == {
        ("not_computed", "superseded_inputs")
    }
    plans_nothing(site)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    plans_nothing(site)


def test_missing_days_still_waiting_read_the_corrected_production(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    first = RetrospectiveRequest.objects.get()
    deliver_retrospective_unit(first.units.get(target_date=LAST).pk)
    site.now += MINUTE
    correct(site, PRODUCTION_FROM, 11)
    reconcile(site.now)
    assert planned_days(site) == QUALIFYING[1:]
    deliver(site)
    site.now += HOUR
    assert planned_days(site) == [LAST]
    assert deliver(site) == [(LAST, "replaced", "")]
    plans_nothing(site)


def test_two_plants_share_the_cycle(site: Morning) -> None:
    filled(site)
    system, plant = neutral_plant(site.monkeypatch, label="other")
    facts = enroll(system, plant, site.monkeypatch)
    count_stations(plant, system.admin, NOW)
    CollectionJob.objects.update(status="succeeded")
    plant.refresh_from_db()
    held_issue(facts, day=LAST, slot=MethodIssue.objects.get(target_date=LAST).slot_at)
    site.monkeypatch.setattr("django.utils.timezone.now", lambda: site.now)
    other = Morning(system, plant, facts, site.monkeypatch, now=site.now)
    for offset in range(PRODUCTION_DAYS_NEEDED + 1):
        other.meter_day(PRODUCTION_FROM + offset * STEP)
    correct(site, PRODUCTION_FROM, 11)
    site.now += HOUR
    plants = []
    for count in (1, 2):
        reconcile(site.now)
        assert RetrospectiveRequest.objects.filter(status="open").count() == count
        plants.append(RetrospectiveRequest.objects.latest("pk").plant_id)
    assert set(plants) == {site.plant.pk, plant.pk}


@pytest.mark.parametrize("registered_later", [False, True])
def test_a_missing_day_is_estimated_at_the_corrected_meter_point(
    calculated: Morning, registered_later: bool
) -> None:
    site = calculated
    inverters_at_the_export_limit(site)
    if registered_later:
        PlantConfiguration.objects.filter(plant=site.plant).update(created_at=NOW)
    training(site, DAY - 75 * STEP, DAY)
    correct_meter_point(site)
    for offset in range(76):
        site.meter_day(DAY - offset * STEP)
    site.now += HOUR
    manual(site)
    assert deliver(site) == [(DAY, "computed", "")]
    assert MethodIssue.objects.filter(issue_at_current_basis(), origin="retrospective").exists()


def test_estimates_follow_a_corrected_meter_point_once_its_production_is_in(
    site: Morning,
) -> None:
    inverters_at_the_export_limit(site)
    filled(site)
    visible = MethodIssue.objects.filter(issue_at_current_basis(), origin="retrospective")
    correct_meter_point(site)
    assert not visible.exists()
    site.now += HOUR
    plans_nothing(site)
    production_arrives(site)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    assert visible.count() == 3
    assert RetrospectiveUnit.objects.filter(outcome="not_computed").count() == 0
    plans_nothing(site)
