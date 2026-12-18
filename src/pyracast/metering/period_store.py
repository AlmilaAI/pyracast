import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, cast

from pyracast.epias import TIMEZONE, EpiasDay, EpiasPlant, EpiasReading, SourceKind
from pyracast.metering.collection_models import (
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterTransmission,
)
from pyracast.metering.models import (
    EpiasSourceKind,
    MeterEdition,
    MeterPublication,
    MeterReceipt,
    MeterReceiptOutcome,
)


@dataclass(frozen=True, slots=True)
class Receipt:
    data: EpiasDay
    available_at: datetime
    publication: MeterPublication | None = None
    record: MeterReceipt | None = None


def matches_period(data: EpiasDay, period: MeterPeriod) -> bool:
    feed = period.collection
    return (
        data.plant.id,
        data.plant.eic,
        data.source_kind,
        data.day,
        data.end_day or data.day,
    ) == (
        feed.provider_plant_id,
        feed.eic,
        feed.source_kind,
        period.period_start,
        period.period_end,
    )


class MeterPeriodStore(Protocol):
    def held(self, requirement: MeterRequirement) -> Receipt | None: ...
    def retain(self, requirement: MeterRequirement, receipt: Receipt) -> None: ...


def _receipt_for(requirement: MeterRequirement) -> MeterReceipt | None:
    if requirement.receipt_id is not None:
        return (
            MeterReceipt.objects.select_related("request", "edition")
            .filter(pk=requirement.receipt_id)
            .first()
        )
    if requirement.active_meter_request_id is not None:
        receipt = (
            MeterReceipt.objects.select_related("request", "edition")
            .filter(request_id=requirement.active_meter_request_id)
            .first()
        )
        if receipt is not None:
            return receipt
    return (
        MeterReceipt.objects.select_related("request", "edition")
        .filter(
            pk__in=MeterTransmission.objects.filter(
                requirement_id=requirement.pk,
                generation=requirement.generation,
                stored_receipt__isnull=False,
            )
            .order_by("-page_number")
            .values("stored_receipt_id")[:1]
        )
        .first()
    )


def _edition_day(receipt: MeterReceipt, edition: MeterEdition, plant: EpiasPlant) -> EpiasDay:
    request = receipt.request
    readings = tuple(
        EpiasReading(
            datetime.fromisoformat(row["period_start"]).astimezone(TIMEZONE),
            row["hour"],
            Decimal(row["total_mwh"]) if row["total_mwh"] is not None else None,
            Decimal(row["sun_mwh"]) if row["sun_mwh"] is not None else None,
            row["total_present"],
            row["sun_present"],
            row["echoed_identifier"],
        )
        for row in edition.readings
    )
    return EpiasDay(
        plant,
        request.wire_start_day,
        readings,
        receipt.acquired_at,
        json.dumps({"items": edition.raw_items}),
        request.endpoint,
        cast(SourceKind, request.product),
        request.wire_end_day if request.product == EpiasSourceKind.SETTLEMENT_INJECTION else None,
        supplied_revision=receipt.supplied_revision,
    )


def receipt_from_record(receipt: MeterReceipt, feed: MeterCollection) -> Receipt | None:
    if (
        receipt.outcome != MeterReceiptOutcome.ADMITTED
        or receipt.edition_id is None
        or (receipt.request.eic and receipt.request.eic != feed.eic)
    ):
        return None
    publication = (
        MeterPublication.objects.select_related("edition")
        .filter(edition_id=receipt.edition_id)
        .first()
    )
    if publication is None:
        return None
    plant = EpiasPlant(feed.provider_plant_id, feed.eic, "", "")
    return Receipt(
        _edition_day(receipt, publication.edition, plant),
        receipt.recorded_at,
        publication=publication,
        record=receipt,
    )


def held_receipt(receipt_id: int, feed: MeterCollection) -> Receipt | None:
    receipt = (
        MeterReceipt.objects.select_related("request", "edition").filter(pk=receipt_id).first()
    )
    return receipt_from_record(receipt, feed) if receipt is not None else None


class PlatformMeterStore:
    def held(self, requirement: MeterRequirement) -> Receipt | None:
        receipt = _receipt_for(requirement)
        return receipt_from_record(receipt, requirement.period.collection) if receipt else None

    def retain(self, requirement: MeterRequirement, receipt: Receipt) -> None:
        pass


store: MeterPeriodStore | None = PlatformMeterStore()
