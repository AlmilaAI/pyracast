from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta

import pytest
from django.db import connections

from pyracast.accounts.authorization import Platform
from pyracast.incidents import candidate_api
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.models import OutageCandidate, PlantIncident
from pyracast.method_forecasts.outage_runtime import (
    _claim,
    _publish,
    evaluate_claim,
    request_outage_rescan,
)
from pyracast.plants.models import Plant
from tests.support.metering import connect, disconnect
from tests.support.outage_scan import (
    STOP_THEN_RECOVERY,
    candidates_page,
    configuration_of,
    decision_evidence,
    earlier_configuration,
    edit_outage,
    history_limit,
    listed_ids,
    new_scan,
    record_outage,
    restart,
    scan_days,
    scan_through,
    site_midnight,
    stale_card_of,
    stations_record,
    write_outage,
)
from tests.support.plant_capacity import MORNING, CapacitySite, make_capacity_site, period

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
SCANNED = date(2026, 11, 26)


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def scanned_site(
    monkeypatch: pytest.MonkeyPatch,
    *,
    before_scan: Callable[[CapacitySite], object] = lambda _site: None,
    meter: bool = False,
) -> tuple[CapacitySite, OutageDetectionScan, OutageCandidate]:
    """A scan through SCANNED + 1 with a pending stop on SCANNED, its list caught up."""
    site = make_capacity_site(monkeypatch, [period(SCANNED - 6 * DAY, 100, 130, 28)])
    if meter:
        connect(site.plant, site.system.admin)
    scan_days(monkeypatch, {SCANNED: STOP_THEN_RECOVERY})
    before_scan(site)
    scan = new_scan(site)
    scan_through(scan, SCANNED + DAY)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(data_status=DetectionDataStatus.AVAILABLE)
    scan.refresh_from_db()
    [stop] = OutageCandidate.objects.filter(plant=site.plant)
    return site, scan, stop


def due(scan: OutageDetectionScan, now: datetime = MORNING) -> None:
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=now)


def unrestarted(site: CapacitySite, scan: OutageDetectionScan, ids: list[int]) -> None:
    """Nothing changed for people, and the next claim continues the scan it had."""
    after = OutageDetectionScan.objects.get(pk=scan.pk)
    assert (after.data_status, after.next_scan_at) == (scan.data_status, scan.next_scan_at)
    assert listed_ids(site) == ids
    assert not OutageCandidate.objects.filter(plant=site.plant, retired_at__isnull=False).exists()
    due(scan)
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    assert claim.generation == scan.checkpoint.get("generation")
    assert claim.previous == scan.processed_through


def later_than_scanned(site: CapacitySite, _record: PlantIncident | None) -> None:
    stations_record(site, SCANNED + 2 * DAY, [3, 7])


def notes_only(site: CapacitySite, record: PlantIncident | None) -> None:
    assert record is not None
    edit_outage(site, record, notes="Inverters 3 and 7 tripped")


def full_stop(site: CapacitySite, _record: PlantIncident | None) -> None:
    write_outage(site, "plant_stopped", SCANNED)


def effect_unknown(site: CapacitySite, _record: PlantIncident | None) -> None:
    write_outage(site, "unknown", SCANNED)


@pytest.mark.parametrize("write", [later_than_scanned, notes_only, full_stop, effect_unknown])
def test_a_write_that_changes_nothing_the_scan_read_owes_no_restart(
    monkeypatch: pytest.MonkeyPatch,
    write: Callable[[CapacitySite, PlantIncident | None], None],
) -> None:
    records: list[PlantIncident] = []
    site, scan, stop = scanned_site(
        monkeypatch,
        before_scan=lambda site: records.append(stations_record(site, SCANNED, [3, 7])),
    )
    ids = listed_ids(site)
    assert stop.pk in ids

    write(site, records[0])

    unrestarted(site, scan, ids)


def test_a_record_after_the_scanned_days_is_read_when_the_scan_reaches_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, _stop = scanned_site(monkeypatch)
    record = stations_record(site, SCANNED + 2 * DAY, [3, 7])

    due(scan)
    claim = _claim(scan.pk, MORNING)

    assert claim is not None
    assert claim.start_day == SCANNED + 2 * DAY
    assert claim.incident_revision_ids == (record.revisions.get().pk,)


def test_a_partial_write_for_a_scan_of_an_earlier_configuration_owes_no_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, _stop = scanned_site(monkeypatch)
    earlier_configuration(site, monkeypatch, MORNING - DAY)
    scan.refresh_from_db()
    ids = listed_ids(site)

    stations_record(site, SCANNED, [3, 7])

    after = OutageDetectionScan.objects.get(pk=scan.pk)
    assert (after.data_status, after.next_scan_at) == (scan.data_status, scan.next_scan_at)
    assert after.restart_owed_from is None
    assert listed_ids(site) == ids


DECEMBER = date(2026, 12, 1)


def december_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[CapacitySite, OutageDetectionScan, OutageCandidate]:
    """A configuration from DECEMBER whose capacity rows begin in October."""
    site = make_capacity_site(monkeypatch, [period(date(2026, 10, 1), 100, 130, 28)])
    earlier_configuration(site, monkeypatch, at(DECEMBER, 6))
    scan_days(monkeypatch, {DECEMBER + 2 * DAY: STOP_THEN_RECOVERY})
    scan = new_scan(site)
    scan_through(scan, DECEMBER + 3 * DAY)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(data_status=DetectionDataStatus.AVAILABLE)
    scan.refresh_from_db()
    assert scan.scanned_from == DECEMBER
    [stop] = OutageCandidate.objects.filter(plant=site.plant)
    return site, scan, stop


def test_a_record_wholly_before_the_first_scanned_day_owes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, stop = december_scan(monkeypatch)
    ids = listed_ids(site)
    assert ids == [stop.pk]
    record_outage(
        site.system,
        site.plant,
        site_midnight(site, date(2026, 10, 10)),
        site_midnight(site, date(2026, 10, 20)),
        "stations_out",
        stations=[3, 7],
    )

    unrestarted(site, scan, ids)


def test_a_record_reaching_into_the_scanned_days_owes_from_the_first_scanned_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, stop = december_scan(monkeypatch)

    stations_record(site, date(2026, 11, 20), [3, 7])

    assert stop.pk not in listed_ids(site)
    scan.refresh_from_db()
    assert scan.restart_owed_from == DECEMBER


def test_a_scan_without_a_first_scanned_day_owes_from_the_records_first_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, stop = scanned_site(monkeypatch)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(scanned_from=None)

    stations_record(site, SCANNED - 3 * DAY, [3, 7])

    assert stop.pk not in listed_ids(site)
    scan.refresh_from_db()
    assert scan.restart_owed_from == SCANNED - 3 * DAY


def test_only_a_seeding_transaction_writes_the_first_scanned_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [period(SCANNED - 6 * DAY, 100, 130, 28)])
    scan_days(monkeypatch, {SCANNED: STOP_THEN_RECOVERY})
    new_scan(site)
    OutageDetectionScan.objects.filter(plant=site.plant).update(checkpoint={})
    scan = OutageDetectionScan.objects.get(plant=site.plant)
    limit = history_limit(site)

    seeding = _claim(scan.pk, MORNING)
    assert seeding is not None
    assert seeding.previous is None
    _publish(seeding, evaluate_claim(seeding, MORNING), MORNING)
    scan.refresh_from_db()
    assert (scan.scanned_from, scan.processed_through) == (limit, seeding.end_day)

    due(scan)
    forward = _claim(scan.pk, MORNING)
    assert forward is not None
    assert forward.previous is not None
    _publish(forward, evaluate_claim(forward, MORNING), MORNING)
    scan.refresh_from_db()
    assert scan.scanned_from == limit
    assert scan.processed_through == forward.end_day

    OutageDetectionScan.objects.filter(pk=scan.pk).update(scanned_from=None)
    request_outage_rescan(Platform(site.system.admin), site.plant.pk, reason="Check", now=MORNING)
    scan.refresh_from_db()
    assert scan.scanned_from == limit

    changed = SCANNED - 2 * DAY
    earlier_configuration(site, monkeypatch, at(changed, 6))
    current = configuration_of(site)
    OutageReferenceDecision.objects.create(
        configuration=current,
        meter_identity_id=None,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(current),
    )
    due(scan)
    after_change = _claim(scan.pk, MORNING)
    assert after_change is not None
    assert after_change.previous is None
    _publish(after_change, evaluate_claim(after_change, MORNING), MORNING)
    scan.refresh_from_db()
    assert scan.scanned_from == after_change.start_day == changed


def owed(site: CapacitySite, scan: OutageDetectionScan) -> OutageDetectionScan:
    stations_record(site, SCANNED, [3, 7])
    scan.refresh_from_db()
    assert scan.restart_owed_from == SCANNED
    return scan


@pytest.mark.parametrize("kind", ["capacity", "rescan", "reference"])
def test_every_restart_pays_an_owed_restart(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    site, scan, stop = scanned_site(monkeypatch)
    owed(site, scan)

    restart(kind, site, entry=1, row=period(SCANNED - 6 * DAY, 100, 131, 28))

    scan.refresh_from_db()
    assert scan.restart_owed_from is None
    assert (scan.restart_owed_configuration_id, scan.restart_owed_meter_id) == (None, None)
    stop.refresh_from_db()
    assert stop.retired_at is not None
    generation = scan.checkpoint["generation"]
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    assert claim.generation == generation


def test_two_partial_writes_before_a_claim_give_one_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, _stop = scanned_site(monkeypatch)
    stations_record(site, SCANNED + DAY, [3])
    stations_record(site, SCANNED, [7])
    scan.refresh_from_db()
    assert scan.restart_owed_from == SCANNED
    generation = scan.checkpoint["generation"]

    first = _claim(scan.pk, MORNING)
    assert first is not None
    _publish(first, evaluate_claim(first, MORNING), MORNING)
    due(scan)
    second = _claim(scan.pk, MORNING)

    assert second is not None
    assert first.generation == second.generation != generation


def test_a_restart_owed_while_the_meter_is_away_is_paid_and_waits_for_the_meter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site, scan, stop = scanned_site(monkeypatch, meter=True)
    meter = scan.checkpoint["meter_identity"]
    assert meter is not None
    owed(site, scan)
    assert scan.restart_owed_meter_id == meter
    assert disconnect(site.plant, site.system.admin)
    assert stop.pk not in listed_ids(site)
    refused = site.client.post(
        f"{site.plant_url}outage-candidates/{stop.pk}/reject/",
        {"expected_revision": stop.revision, "reason": "Known"},
        content_type="application/json",
    )
    assert refused.status_code == 404, refused.content

    assert _claim(scan.pk, MORNING) is None

    scan.refresh_from_db()
    assert scan.restart_owed_from is None
    assert scan.checkpoint["meter_identity"] == meter
    assert scan.processed_through == history_limit(site) - DAY
    stop.refresh_from_db()
    assert stop.retired_at is not None


def test_a_restart_owed_before_a_configuration_change_retires_exactly_the_cards_it_hid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder: list[int] = []

    def with_earlier_configuration(site: CapacitySite) -> None:
        holder.append(earlier_configuration(site, monkeypatch, at(SCANNED - 8 * DAY, 12)))

    site, scan, stop = scanned_site(monkeypatch, before_scan=with_earlier_configuration)
    card_9 = stale_card_of(stop, holder[0], -2 * DAY)
    scanned_configuration = scan.configuration_id
    owed(site, scan)
    earlier_configuration(site, monkeypatch, MORNING)
    stations_record(site, SCANNED - DAY, [5])
    scan.refresh_from_db()
    assert (scan.restart_owed_from, scan.restart_owed_configuration_id) == (
        SCANNED,
        scanned_configuration,
    )

    claim = _claim(scan.pk, MORNING)

    assert claim is not None
    retired = OutageCandidate.objects.get(pk=stop.pk).retired_at
    assert retired is not None
    scan.refresh_from_db()
    assert scan.configuration_id != scanned_configuration
    assert scan.restart_owed_from is None
    _publish(claim, evaluate_claim(claim, MORNING), claim.lease_end)
    assert OutageCandidate.objects.get(pk=stop.pk).retired_at == retired
    assert OutageCandidate.objects.get(pk=card_9.pk).retired_at is None
    ids = [row["id"] for row in candidates_page(site.client, site)["results"]]
    assert stop.pk not in ids
    assert card_9.pk in ids
    refused = site.client.post(
        f"{site.plant_url}outage-candidates/{stop.pk}/reject/",
        {"expected_revision": stop.revision, "reason": "Known"},
        content_type="application/json",
    )
    assert refused.status_code == 404, refused.content


@pytest.mark.parametrize("scope_change", ["configuration", "meter"])
def test_reviews_wait_for_an_owed_restart_after_its_scope_changes(
    monkeypatch: pytest.MonkeyPatch, scope_change: str
) -> None:
    holder: list[int] = []

    def with_earlier_configuration(site: CapacitySite) -> None:
        holder.append(earlier_configuration(site, monkeypatch, at(SCANNED - 8 * DAY, 12)))

    site, scan, stop = scanned_site(
        monkeypatch, before_scan=with_earlier_configuration, meter=scope_change == "meter"
    )
    card_9 = stale_card_of(stop, holder[0], -2 * DAY)
    owed(site, scan)
    if scope_change == "configuration":
        earlier_configuration(site, monkeypatch, MORNING)
    else:
        assert disconnect(site.plant, site.system.admin)

    page = candidates_page(site.client, site)
    refused = site.client.post(
        f"{site.plant_url}outage-candidates/{card_9.pk}/reject/",
        {"expected_revision": card_9.revision, "reason": "Known"},
        content_type="application/json",
    )

    assert page["data_status"] == DetectionDataStatus.PENDING
    assert (page["evaluated_at"], page["last_usable_at"], page["processed_through"]) == (
        None,
        None,
        None,
    )
    assert [row["id"] for row in page["results"]] == [card_9.pk]
    assert refused.status_code == 409, refused.content
    assert OutageCandidate.objects.get(pk=card_9.pk).review_status == "pending"


@pytest.mark.parametrize("read", ["detection_status", "available_candidates"])
def test_no_list_answer_shows_a_hidden_card_beside_the_status_its_write_set(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    site, scan, stop = scanned_site(monkeypatch)
    original: Callable[[Plant], object] = getattr(candidate_api, read)

    def committed_write() -> None:
        try:
            owed(site, scan)
        finally:
            connections.close_all()

    def write_before_reading(plant: Plant) -> object:
        with ThreadPoolExecutor(1) as pool:
            pool.submit(committed_write).result(timeout=20)
        return original(plant)

    monkeypatch.setattr(candidate_api, read, write_before_reading)
    during = candidates_page(site.client, site)
    monkeypatch.setattr(candidate_api, read, original)
    after = candidates_page(site.client, site)

    assert not (
        stop.pk in [row["id"] for row in during["results"]]
        and during["data_status"] == DetectionDataStatus.PENDING
    )
    assert stop.pk not in [row["id"] for row in after["results"]]
    assert after["data_status"] == DetectionDataStatus.PENDING


def test_partial_outage_wakes_unverified_or_unresolved_scan_with_or_without_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.utils import timezone

    site = make_capacity_site(monkeypatch, [period(SCANNED - 6 * DAY, 100, 130, 28)])
    configuration = configuration_of(site)
    future = MORNING + timedelta(hours=2)
    monkeypatch.setattr(timezone, "now", lambda: MORNING)

    # (1) processed_through is None (unverified scan waiting for recheck).
    scan = OutageDetectionScan.objects.create(
        plant=site.plant,
        configuration=configuration,
        next_scan_at=future,
        processed_through=None,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
    )
    stations_record(site, SCANNED, [3, 7])
    scan.refresh_from_db()
    assert scan.next_scan_at == MORNING
    assert scan.restart_owed_from is None

    # (2) processed_through is before the partial outage day (not has_scanned).
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        processed_through=SCANNED - 7 * DAY,
        scanned_from=SCANNED - 6 * DAY,
        next_scan_at=future,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
    )
    stations_record(site, SCANNED + DAY, [4])
    scan.refresh_from_db()
    assert scan.next_scan_at == MORNING
    assert scan.restart_owed_from is None
