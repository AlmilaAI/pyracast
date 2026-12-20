from datetime import datetime

from pyracast.incidents.capacity_in_service import DetectionInputs, first_detection_change
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    has_scanned,
)
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.models import Plant


def wake_unverified_scan(plant: Plant, now: datetime) -> None:
    """Nudge an unverified or unresolved scan when outage history changed.

    Caller holds the plant lock.
    """
    scan = OutageDetectionScan.objects.select_for_update().filter(plant=plant).first()
    if (
        scan is not None
        and plant.current_configuration_id is not None
        and (
            scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
            or bool(scan.reference_unresolved_reason)
        )
    ):
        scan.next_scan_at = now
        scan.save(update_fields=("next_scan_at",))


def outage_records_changed(
    plant: Plant, before: DetectionInputs, after: DetectionInputs, now: datetime
) -> None:
    """Owe the scan a restart when the write changed what it read on a day it has scanned.

    The caller holds the plant lock; the scan is locked after it, as a claim does."""
    scan = OutageDetectionScan.objects.select_for_update().filter(plant=plant).first()
    configuration_id = plant.current_configuration_id
    if scan is None or configuration_id is None:
        return
    if scan.processed_through is None:
        if (
            scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
            or bool(scan.reference_unresolved_reason)
        ) and before != after:
            scan.next_scan_at = now
            scan.save(update_fields=("next_scan_at",))
        return
    first = first_detection_change(
        capacity_rows(current_capacity(plant.pk)),
        before,
        after,
        plant.region.timezone,
        since=scan.scanned_from,
    )
    if first is None or not has_scanned(scan, configuration_id, first):
        if (
            scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
            or bool(scan.reference_unresolved_reason)
        ) and before != after:
            scan.next_scan_at = now
            scan.save(update_fields=("next_scan_at",))
        return
    if scan.restart_owed_from is None:
        scan.restart_owed_from = first
        scan.restart_owed_configuration_id = scan.configuration_id
        scan.restart_owed_meter_id = scan.checkpoint.get("meter_identity")
    else:
        scan.restart_owed_from = min(scan.restart_owed_from, first)
    scan.data_status = DetectionDataStatus.PENDING
    scan.next_scan_at = now
    scan.save(
        update_fields=(
            "restart_owed_from",
            "restart_owed_configuration",
            "restart_owed_meter",
            "data_status",
            "next_scan_at",
        )
    )
