"""The scan for short stops runs no more: no save wakes it and no plant waits for it."""

from collections.abc import Callable
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from dramatiq.brokers.stub import StubBroker

from pyracast.incidents.detection_state import DetectionDataStatus, OutageDetectionScan
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.production_changes import ObservationInput
from tests.support.domain import NOW, System
from tests.support.outage_scan import configuration_of, listed_ids, write_outage
from tests.support.plant_capacity import MORNING, SECOND, TODAY, CapacitySite
from tests.support.plant_capacity import capacity_site as capacity_site
from tests.support.plant_operations import make_plant
from tests.support.production_changes import provider
from tests.support.production_files import import_file
from tests.support.provisional_measurements import acquisition

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


def stored_scan(site: CapacitySite, status: DetectionDataStatus) -> OutageDetectionScan:
    configuration = configuration_of(site)
    return OutageDetectionScan.objects.create(
        plant=site.plant,
        configuration=configuration,
        next_scan_at=MORNING + DAY,
        processed_through=TODAY - DAY,
        data_status=status,
        restart_owed_from=TODAY - 3 * DAY,
        restart_owed_configuration=configuration,
        checkpoint={"meter_identity": None},
    )


def open_short_stop(site: CapacitySite) -> OutageCandidate:
    start = datetime.combine(TODAY - 2 * DAY, time(9), ZoneInfo("UTC"))
    end = start + 2 * HOUR
    support = [[start.isoformat(), end.isoformat()]]
    card = OutageCandidate.objects.create(
        plant=site.plant,
        kind="short_stop",
        status="recovered",
        priority="red",
        starts_at=start,
        ends_at=end,
        observed_through=end,
        actual_mwh=0,
        expected_mwh=100,
        severity=1,
        evidence={"configuration_id": configuration_of(site).pk},
        evidence_start=start,
        evidence_end=end,
        evaluated_at=MORNING,
        algorithm_version="recorded",
        tracked_from=start,
        tracked_through=end,
        tracked_support=support,
    )
    OutageCandidateEvidence.objects.create(candidate=card, revision=1, support=support)
    return card


def record_outage(effect: str) -> Callable[[CapacitySite], None]:
    return lambda site: write_outage(site, effect, TODAY - 4 * DAY)


def correct_capacity(**changes: Any) -> Callable[[CapacitySite], None]:
    def save(site: CapacitySite) -> None:
        response = site.save("correct", entry=2, **(SECOND | changes))
        assert response.status_code == 200, response.content

    return save


@pytest.mark.parametrize(
    "save",
    [
        pytest.param(record_outage("plant_stopped"), id="stop"),
        pytest.param(
            lambda site: write_outage(site, "reduced_capacity", TODAY - 4 * DAY), id="part"
        ),
        pytest.param(correct_capacity(dc_capacity_mw=131), id="panel-capacity"),
        pytest.param(correct_capacity(first_day="2026-03-06"), id="first-day"),
    ],
)
def test_a_save_leaves_the_stored_scan_and_its_cards_alone(
    capacity_site: CapacitySite, save: Callable[[CapacitySite], None]
) -> None:
    site = capacity_site
    stored_scan(site, DetectionDataStatus.UNSUPPORTED_CONFIGURATION)
    open_short_stop(site)
    tables = (OutageDetectionScan, OutageCandidate, OutageCandidateEvidence)
    before = [list(model.objects.values()) for model in tables]

    save(site)

    assert [list(model.objects.values()) for model in tables] == before


def test_an_owed_restart_that_never_comes_hides_and_blocks_no_card(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    stored_scan(site, DetectionDataStatus.PENDING)
    card = open_short_stop(site)

    assert listed_ids(site) == [card.pk]
    response = site.client.post(
        f"{site.plant_url}outage-candidates/{card.pk}/reject/",
        {"expected_revision": card.revision, "reason": "Known"},
        content_type="application/json",
    )

    assert response.status_code == 200, response.content
    card.refresh_from_db()
    assert card.review_status == "rejected"


def imported_file(system: System, plant: Any) -> None:
    start = NOW - DAY
    import_file(
        system, plant, [ObservationInput(start, start + HOUR, Decimal(20), "valid", "Meter")]
    )


def collected_day(system: System, plant: Any) -> None:
    acquisition((plant.current_configuration, provider(system, plant)))


@pytest.mark.parametrize("arrive", [imported_file, collected_day])
def test_new_readings_queue_no_scan(
    monkeypatch: pytest.MonkeyPatch, arrive: Callable[[System, Any], None]
) -> None:
    system, plant = make_plant(monkeypatch)
    arrive(system, plant)
    broker = StubBroker()
    phases = dict(dispatcher.phases(register_actors(broker), NOW))

    outcome = phases["outage_detection"]()

    assert outcome.error == ""
    assert "detect_outages" not in broker.actors
    assert not OutageDetectionScan.objects.exists()
