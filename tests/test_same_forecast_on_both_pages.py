from collections.abc import Collection, Sequence
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.candidates import RejectCandidate, review_candidate
from pyracast.incidents.models import StopDecision
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import OfficialScheduleHour
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    MethodIssue,
    Plant,
    ProductionObservation,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.official_schedule import stored_snapshot
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.stop_questions import asked_stop

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
QUARTER = timedelta(minutes=15)
NOON = (10, 11, 12)
# The forecast of the morning is right in every hour that counts, the afternoon's 1 MWh off. The
# afternoon's stands all the same where it was the last one before the plan was due.
MORNING, AFTERNOON, AFTER_THE_PLAN = time(9, 50), time(12, 50), time(16, 20)


def _issue(
    read: SeriesReads, offset: int, clock: time, power_mw: float = 70, noon: float | None = None
) -> MethodIssue:
    by_hour = None if noon is None else dict.fromkeys(NOON, noon)
    issued_at = datetime.combine(local_day(offset - 1), clock, ISTANBUL)
    return read.issue(offset, issued_at=issued_at, power_mw=power_mw, by_hour=by_hour)


def _metered(
    read: SeriesReads, offset: int, energies: Sequence[float], *, curtailed: Collection[int] = ()
) -> None:
    configuration = read.plant.current_configuration
    assert configuration is not None
    start = plan_day_start(read, offset)
    step = 24 * HOUR / len(energies)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=read.plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            code_run=configuration.code_run,
            starts_at=start + index * step,
            ends_at=start + (index + 1) * step,
            energy_mwh=energy,
            quality="curtailed" if index in curtailed else "valid",
            source="meter",
            recorded_by=read.system.member,
        )
        for index, energy in enumerate(energies)
    )


def _low_noon(read: SeriesReads, offset: int, *, curtailed: Collection[int] = ()) -> datetime:
    """A day whose readings at noon are zero; gives the start of those hours."""
    energies = [0 if hour in NOON else 70 for hour in range(24)]
    _metered(read, offset, energies, curtailed=curtailed)
    _issue(read, offset, MORNING)
    _issue(read, offset, AFTERNOON, power_mw=69, noon=40)
    return plan_day_start(read, offset) + NOON[0] * HOUR


def _day_by_quarters(read: SeriesReads, offset: int) -> None:
    """The morning's quarters are right, the afternoon's only in the sum of each hour."""
    start = plan_day_start(read, offset)
    swinging = [20 if index % 2 else 10 for index in range(96)]
    _metered(read, offset, swinging)
    for clock, hourly_mwh, quarters in (
        (MORNING, 61, swinging),
        (AFTERNOON, 60, [15] * 96),
    ):
        issue = _issue(read, offset, clock, power_mw=hourly_mwh)
        assert issue.payloads is not None
        by_hour = deepcopy(issue.payloads["60"])
        by_quarter = deepcopy(by_hour) | {
            "resolution_minutes": 15,
            "intervals": [
                {
                    "start": (start + index * QUARTER).isoformat(),
                    "end": (start + (index + 1) * QUARTER).isoformat(),
                    "mean_power_mw": energy * 4,
                    "energy_mwh": energy,
                    "partial_energy_mwh": energy,
                    "coverage_fraction": 1.0,
                    "complete": True,
                    "quality_flags": [],
                }
                for index, energy in enumerate(quarters)
            ],
        }
        stored_again(
            issue,
            payloads={"15": by_quarter, "60": by_hour},
            outage_scenarios={"15": None, "60": None},
        )


def _limited_day(read: SeriesReads, offset: int) -> None:
    _low_noon(read, offset, curtailed=NOON)


def _day_with_false_zeros(read: SeriesReads, offset: int) -> None:
    noon = _low_noon(read, offset)
    scope = (read.system.tenant.pk, read.system.region.pk, read.plant.pk)
    card = asked_stop(read.plant, noon, noon + 3 * HOUR)
    review_candidate(
        WorkspaceMember(read.system.member),
        *scope,
        candidate_id=card.pk,
        expected_revision=card.revision,
        decision=RejectCandidate(""),
    )
    StopDecision.objects.filter(candidate=card).update(still_standing=False)


def _day_with_an_outage(read: SeriesReads, offset: int) -> None:
    noon = _low_noon(read, offset)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Outage",
        notes="",
        starts_at=noon,
        ends_at=noon + 3 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )


def _licensed_day(read: SeriesReads, offset: int) -> None:
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(offset),
        origin=RegimeOrigin.WORKSPACE,
    )
    read.meter(offset, 70)
    _issue(read, offset, MORNING, power_mw=65)
    _issue(read, offset, AFTER_THE_PLAN)


def _linked_day(read: SeriesReads, offset: int) -> None:
    """The plan names no figure for noon."""
    noon = _low_noon(read, offset)
    _issue(read, offset, AFTER_THE_PLAN)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=offset)
    snapshot = stored_snapshot(mapping, local_day(offset), NOW - HOUR, digest="a" * 64)
    start, end = local_day_bounds(local_day(offset), "Europe/Istanbul")
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(snapshot=snapshot, interval_start=hour, planned_mwh=Decimal(65))
        for index in range((end - start) // HOUR)
        if not noon <= (hour := start + index * HOUR) < noon + 3 * HOUR
    )


DAYS = (
    (_day_by_quarters, AFTERNOON),
    (_limited_day, AFTERNOON),
    (_day_with_false_zeros, AFTERNOON),
    (_day_with_an_outage, AFTERNOON),
    (_licensed_day, MORNING),
    (_linked_day, AFTERNOON),
)


def test_forecast_and_comparison_name_the_same_forecast_for_every_kind_of_past_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    Plant.objects.filter(pk=read.plant.pk).update(forecast_interval_minutes=15)
    read.plant.refresh_from_db()
    first = -len(DAYS)
    for offset, (prepare, _clock) in enumerate(DAYS, first):
        prepare(read, offset)

    compared = {
        date.fromisoformat(day["date"]): datetime.fromisoformat(day["forecast_slot_at"])
        for day in read.compare(first, -1)
    }
    shown = {
        local_day(offset): MethodIssue.objects.get(
            pk=read.read("forecast", date=local_day(offset).isoformat())["selection"]["forecast_id"]
        ).slot_at
        for offset in range(first, 0)
    }

    assert compared == shown
    assert compared == {
        local_day(offset): datetime.combine(local_day(offset - 1), clock, ISTANBUL).astimezone(UTC)
        for offset, (_prepare, clock) in enumerate(DAYS, first)
    }
