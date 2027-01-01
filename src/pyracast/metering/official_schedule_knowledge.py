from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import datetime
from functools import partial

from django.db import transaction
from django.db.models import Exists, F, Max, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from pyracast.epias import TIMEZONE
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    OfficialEdition,
    OfficialInput,
    OfficialRequest,
    OfficialScheduleBasis,
    OfficialScheduleMapping,
    OfficialScheduleSource,
    ScheduleKnowledge,
    ScheduleReceipt,
    ScheduleReceiptCompleteness,
    ScheduleState,
)
from pyracast.metering.official_schedule_publication import OfficialScheduleUnitInput
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.customer_order import region_ids, silent_by
from pyracast.regions.models import approved_at_current_revision

type Clock = Callable[[], datetime]


def publish_official_schedule_availability(plant_id: int, *, clock: Clock | None = None) -> int:
    if not transaction.get_autocommit():
        return 0
    with transaction.atomic():
        if not Plant.objects.select_for_update().filter(pk=plant_id).exists():
            return 0
        history = ScheduleKnowledge.objects.filter(plant_id=plant_id)
        pending = list(history.filter(available_at=None).order_by("sequence"))
        if not pending:
            return 0
        prior = history.aggregate(last=Max("available_at"))["last"]
        stamp = (clock or timezone.now)()
        if prior is not None:
            stamp = max(stamp, prior)
        for row in pending:
            stamp = max(stamp, row.recorded_at)
            row.available_at = stamp
        ScheduleKnowledge.objects.bulk_update(pending, ["available_at"])
        return len(pending)


def reconcile_official_schedule_availability(
    *, clock: Clock | None = None, limit: int = 200
) -> int:
    if not transaction.get_autocommit():
        return 0
    plants = (
        ScheduleKnowledge.objects.filter(available_at=None)
        .order_by("plant_id")
        .values_list("plant_id", flat=True)
        .distinct()[:limit]
    )
    return sum(publish_official_schedule_availability(pk, clock=clock) for pk in plants)


def standing_basis_confirmations() -> QuerySet[OfficialScheduleBasis]:
    """A basis we set ourselves stands only while nobody outside Pyracast sees the plant."""
    ours = silent_by("mapping__plant__region", region_ids)
    return OfficialScheduleBasis.objects.filter(Q(confirmed_by__isnull=False) | ours)


def record_knowledge(
    plant_id: int,
    *,
    basis: OfficialScheduleBasis | None = None,
    availability_clock: Clock | None = None,
) -> ScheduleKnowledge:
    plant = (
        Plant.objects.select_for_update(of=("self",))
        .select_related("current_configuration")
        .get(pk=plant_id)
    )
    configuration = plant.current_configuration
    eic = configuration.eic if configuration is not None else None
    revision_id = None
    connection = EpiasConnection.objects.filter(plant_id=plant_id, enabled=True).first()
    if connection is not None:
        eic = connection.eic
        revision_id = (
            EpiasConnectionRevision.objects.filter(
                connection=connection, revision=connection.revision
            )
            .values_list("pk", flat=True)
            .first()
        )
    last = ScheduleKnowledge.objects.filter(plant_id=plant_id).aggregate(last=Max("sequence"))[
        "last"
    ]
    knowledge = ScheduleKnowledge.objects.create(
        plant=plant,
        sequence=(last or 0) + 1,
        recorded_at=timezone.now(),
        configuration=configuration,
        enabled_connection_revision_id=revision_id,
        comparison_eic=eic,
        basis=basis,
    )
    transaction.on_commit(
        partial(publish_official_schedule_availability, plant_id, clock=availability_clock),
        robust=True,
    )
    return knowledge


def mapping_units(mapping: OfficialScheduleMapping) -> tuple[OfficialScheduleUnitInput, ...]:
    return tuple(
        OfficialScheduleUnitInput(organization, identifier, eic)
        for organization, identifier, eic in mapping.units.order_by(
            "organization_id", "uevcb_id"
        ).values_list("organization_id", "uevcb_id", "uevcb_eic")
    )


def record_mapping_state(
    knowledge: ScheduleKnowledge,
    mapping: OfficialScheduleMapping,
    *,
    units: Iterable[OfficialScheduleUnitInput] | None = None,
    pms_id: int | None = None,
) -> None:
    previous = mapping.states.order_by("-knowledge__sequence").first()
    if units is not None:
        ordered = [asdict(unit) for unit in sorted(units)]
    elif previous:
        ordered = previous.verified_units
        pms_id = previous.pms_plant_id
    else:
        ordered = [asdict(unit) for unit in mapping_units(mapping)]
        pms_id = mapping.pms_plant_id
    values = ScheduleState(
        knowledge=knowledge,
        mapping=mapping,
        ends_before=mapping.ends_before,
        revoked_at=mapping.revoked_at,
        vetoed=mapping.revoked_by_id is not None,
        catalogue_contradicted_on=mapping.catalogue_contradicted_on,
        verified_revision_id=mapping.verified_revision_id,
        pms_plant_id=pms_id,
        verified_units=ordered,
    )
    if previous is None or any(
        getattr(previous, key) != getattr(values, key)
        for key in (
            "ends_before",
            "revoked_at",
            "vetoed",
            "catalogue_contradicted_on",
            "verified_revision_id",
            "pms_plant_id",
            "verified_units",
        )
    ):
        values.save(force_insert=True)


def available_knowledge(
    plant: Plant | None, known_by: datetime | None
) -> QuerySet[ScheduleKnowledge]:
    rows = ScheduleKnowledge.objects.filter(available_at__isnull=False)
    if plant is not None:
        rows = rows.filter(plant=plant)
    if known_by is not None:
        rows = rows.filter(available_at__lte=known_by)
    return rows


def known_mappings(plant: Plant | None, known_by: datetime | None) -> QuerySet[ScheduleState]:
    history = ScheduleKnowledge.objects.filter(plant_id=OuterRef("mapping__plant_id"))
    states = ScheduleState.objects.all()
    if plant is not None:
        states = states.filter(mapping__plant=plant)
    if known_by is None:
        blocked = history.filter(available_at=None)
    else:
        blocked = history.filter(history_uncertain_before__gt=known_by)
        states = states.exclude(
            Exists(
                ScheduleState.objects.filter(
                    mapping_id=OuterRef("mapping_id"), uncertain_before__gt=known_by
                )
            )
        )
    latest = (
        states.filter(knowledge__in=available_knowledge(plant, known_by))
        .order_by("mapping_id", "-knowledge__available_at", "-knowledge__sequence", "-pk")
        .distinct("mapping_id")
    )
    return ScheduleState.objects.filter(
        ~Exists(blocked),
        active_plant("mapping__plant__"),
        approved_at_current_revision("mapping__plant__region__"),
        mapping__plant__region__timezone=TIMEZONE.key,
        pk__in=latest.values("pk"),
        revoked_at=None,
    )


def complete_receipts() -> QuerySet[ScheduleReceipt]:
    return ScheduleReceipt.objects.filter(completeness=ScheduleReceiptCompleteness.COMPLETE)


def _newest_receipts() -> QuerySet[ScheduleReceipt]:
    later = complete_receipts().filter(
        mapping_id=OuterRef("mapping_id"),
        target_date=OuterRef("target_date"),
        knowledge__sequence__gt=OuterRef("knowledge__sequence"),
    )
    return complete_receipts().filter(~Exists(later))


def _newer_editions_readable() -> Q:
    """Reading again needs no call only while every unit's last request has a result."""
    last_request = OfficialRequest.objects.filter(
        scope_key=OuterRef("edition__scope_key")
    ).order_by("-pk")
    inputs = OfficialInput.objects.filter(receipt=OuterRef("pk")).alias(
        held=Subquery(last_request.values("result_edition__edition_number")[:1])
    )
    return Q(
        Exists(inputs.filter(held__gt=F("edition__edition_number"))),
        ~Exists(inputs.filter(held=None)),
    )


def outdated_receipts() -> QuerySet[ScheduleReceipt]:
    changed = OfficialEdition.objects.filter(edition_number__gt=1)
    older = OfficialInput.objects.filter(
        edition__scope_key__in=changed.values("scope_key"),
    ).filter(
        Exists(
            changed.filter(
                scope_key=OuterRef("edition__scope_key"),
                edition_number__gt=OuterRef("edition__edition_number"),
            )
        )
    )
    candidates = _newest_receipts().filter(pk__in=older.values("receipt_id"))
    return ScheduleReceipt.objects.filter(
        _newer_editions_readable(), pk__in=candidates.values("pk").distinct()
    )


def current_receipts() -> QuerySet[ScheduleReceipt]:
    return _newest_receipts().exclude(_newer_editions_readable())


def latest_receipts(
    rows: QuerySet[ScheduleReceipt], known_by: datetime | None = None
) -> QuerySet[ScheduleReceipt]:
    complete = rows.filter(
        completeness=ScheduleReceiptCompleteness.COMPLETE, knowledge__available_at__isnull=False
    )
    if known_by is not None:
        complete = complete.filter(knowledge__available_at__lte=known_by)
    # Select the winner before testing its outcome. A withheld edition supersedes an older total.
    winners = complete.order_by(
        "mapping_id",
        "target_date",
        "-knowledge__sequence",
        "-pk",
    ).distinct("mapping_id", "target_date")
    return ScheduleReceipt.objects.filter(pk__in=winners.values("pk"))


def decision_receipts(
    plant: Plant, rows: QuerySet[ScheduleReceipt], known_by: datetime | None
) -> QuerySet[ScheduleReceipt]:
    active = known_mappings(plant, known_by).filter(
        Q(ends_before=None) | Q(ends_before__gt=OuterRef("target_date")),
        mapping__starts_on__lte=OuterRef("target_date"),
    )
    manual = Q(mapping__source=OfficialScheduleSource.MANUAL)
    masked = Q(Exists(active.filter(manual)))
    if known_by is not None:
        masked |= Q(
            Exists(
                ScheduleState.objects.filter(
                    manual,
                    mapping__plant=plant,
                    mapping__created_at__lte=known_by,
                    mapping__starts_on__lte=OuterRef("target_date"),
                    uncertain_before__gt=known_by,
                )
            )
        )
    return latest_receipts(rows.filter(mapping__plant=plant), known_by).filter(
        Exists(active.filter(mapping_id=OuterRef("mapping_id"), catalogue_contradicted_on=None)),
        manual | ~masked,
        outcome="coherent",
        snapshot__mapping_id=F("mapping_id"),
        snapshot__target_date=F("target_date"),
    )
