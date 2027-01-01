from collections.abc import Callable, Collection, Sequence, Set
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, TypedDict, cast
from uuid import UUID

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.expressions import BaseExpression, Combinable
from django.db.models.functions import Coalesce
from django.db.models.lookups import Exact, IsNull
from django.utils import timezone

from pyracast.accounts.authorization import require_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.background.clock import Clock
from pyracast.eic import is_eic
from pyracast.epias import (
    SCHEDULE_ORG_BATCH,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasError,
    EpiasScheduleUnit,
    OfficialKgupDay,
    kgup_day_bounds,
)
from pyracast.metering.client import get_epias_client
from pyracast.metering.market_admission import manual_request, owns_permit
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    OfficialEdition,
    OfficialInput,
    OfficialScheduleBasis,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    OfficialScheduleUnit,
    OfficialSubscription,
    ScheduleReceipt,
)
from pyracast.metering.official_acquisition import Acquisition
from pyracast.metering.official_evidence import UnitIdentity, as_day
from pyracast.metering.official_publications import UNIT_LISTS, OfficialPublications
from pyracast.metering.official_schedule_knowledge import (
    available_knowledge,
    decision_receipts,
    known_mappings,
    mapping_units,
    record_knowledge,
    record_mapping_state,
    standing_basis_confirmations,
)
from pyracast.metering.official_schedule_precedence import (
    covers_day,
    preferred_schedule_mappings,
)
from pyracast.metering.official_schedule_publication import (
    CoherentPlan,
    ScheduleRead,
    UnpublishedPlan,
    WithheldPlan,
    evidence,
    series_digest,
    unit_series,
    validated_plan_publication,
)
from pyracast.metering.official_schedule_publication import (
    OfficialScheduleUnitInput as OfficialScheduleUnitInput,
)
from pyracast.metering.official_schedule_scheduler import (
    eligible_mappings,
    removed_under,
    resume_shadowed_schedule_jobs,
    schedule_plants,
)
from pyracast.metering.official_subscriptions import reconcile_subscriptions, subscribe
from pyracast.metering.plan_identity import (
    continues_plan_link,
    mapping_plan_identity,
    plan_identity,
    vetoed,
)
from pyracast.metering.plan_months import PlanMonths
from pyracast.metering.plant_code_models import (
    EicVerification,
    PlantCodeProposal,
    VerificationAction,
)
from pyracast.plants.capacity import current_capacity
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    PlantEventAction,
)
from pyracast.plants.past_start import oldest_first_day
from pyracast.plants.plan_source import OfficialPlanHour
from pyracast.regions.customer_order import region_ids, silent_by
from pyracast.regions.models import Region

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

MAX_SCHEDULE_UNITS = 8
AUTO_HISTORY_DAYS = 364
DISCOVERY_SECONDS = 120
HOUR = timedelta(hours=1)


@dataclass(slots=True)
class SchedulePublication:
    token: UUID
    clock: Clock
    lock_lease: Callable[[datetime], bool]
    recheck_requested_at: datetime | None = None
    refresh: bool = False
    repair: bool = False
    purpose: str = "daily"
    months: PlanMonths | None = None
    retry_at: datetime | None = None
    repair_requested_at: datetime | None = None

    def lock_permit(self) -> bool:
        return owns_permit(self.token, self.clock.now())

    def lock_current_job(self) -> bool:
        return self.lock_lease(self.clock.now()) and owns_permit(self.token, self.clock.now())


def _validate_units(units: Sequence[OfficialScheduleUnitInput]) -> None:
    if (
        not 1 <= len(units) <= MAX_SCHEDULE_UNITS
        or len({unit.uevcb_id for unit in units}) != len(units)
        or len({unit.uevcb_eic for unit in units}) != len(units)
        or any(
            not 1 <= unit.organization_id < 2**63
            or isinstance(unit.organization_id, bool)
            or not 1 <= unit.uevcb_id < 2**63
            or isinstance(unit.uevcb_id, bool)
            or not is_eic(unit.uevcb_eic)
            for unit in units
        )
    ):
        raise EpiasError("invalid_epias_schedule_mapping", retryable=False)


class CatalogueContradictionError(EpiasError):
    def __init__(self) -> None:
        super().__init__(
            "epias_schedule_identity_mismatch",
            retryable=False,
            call=EpiasCall.UNITS_BY_PLANT,
        )


def _verify_manual_plant_catalogue(
    provider: EpiasClient | OfficialPublications,
    plant_code: str | None,
    units: Sequence[OfficialScheduleUnitInput],
    target_date: date,
    deadline: float | None,
) -> None:
    if not plant_code:
        return
    try:
        pms_id = provider.pms_plant_id(plant_code, target_date, deadline=deadline)
    except EpiasError as error:
        if str(error) == "epias_schedule_discovery_unmatched":
            return
        raise
    listed = provider.pms_schedule_units(pms_id, target_date, deadline=deadline)
    if not listed:
        return
    matches_by_unit = [
        (
            unit,
            {
                (entry.id, entry.eic)
                for entry in listed
                if entry.id == unit.uevcb_id or entry.eic == unit.uevcb_eic
            },
        )
        for unit in units
    ]
    if any(len(matches) > 1 for _, matches in matches_by_unit):
        raise EpiasError(
            "epias_schedule_discovery_ambiguous",
            retryable=False,
            call=EpiasCall.UNITS_BY_PLANT,
        )
    for unit, matches in matches_by_unit:
        if not matches:
            raise CatalogueContradictionError
        ((entry_id, entry_eic),) = matches
        if entry_id != unit.uevcb_id or (
            entry_eic is not None and is_eic(entry_eic) and entry_eic != unit.uevcb_eic
        ):
            raise CatalogueContradictionError


def _verify_units(
    provider: EpiasClient | OfficialPublications,
    units: Sequence[OfficialScheduleUnitInput],
    target_date: date,
    deadline: float | None,
) -> dict[OfficialScheduleUnitInput, EpiasScheduleUnit]:
    catalogs = {
        identifier: provider.schedule_units(identifier, target_date, deadline=deadline)
        for identifier in dict.fromkeys(unit.organization_id for unit in units)
    }
    confirmed: dict[OfficialScheduleUnitInput, EpiasScheduleUnit] = {}
    for unit in units:
        matches = [
            entry
            for entry in catalogs[unit.organization_id]
            if entry.id == unit.uevcb_id or entry.eic == unit.uevcb_eic
        ]
        if len(matches) != 1 or (matches[0].id, matches[0].eic) != (unit.uevcb_id, unit.uevcb_eic):
            raise EpiasError("epias_schedule_identity_mismatch", retryable=False)
        confirmed[unit] = matches[0]
    return confirmed


def _units_of_other_plants(
    plant: Plant, units: Collection[OfficialScheduleUnitInput]
) -> QuerySet[OfficialScheduleUnit]:
    return OfficialScheduleUnit.objects.filter(
        Q(uevcb_id__in=[unit.uevcb_id for unit in units])
        | Q(uevcb_eic__in=[unit.uevcb_eic for unit in units]),
        mapping__plant__region__tenant_id=plant.region.tenant_id,
        mapping__revoked_at__isnull=True,
    ).exclude(mapping__plant=plant)


def _reject_shared_units(
    plant: Plant,
    units: Sequence[OfficialScheduleUnitInput],
    starts_on: date,
    ends_before: date | None,
) -> None:
    other_plant_units = _units_of_other_plants(plant, units).filter(
        Q(mapping__ends_before__isnull=True) | Q(mapping__ends_before__gt=starts_on)
    )
    if ends_before is not None:
        other_plant_units = other_plant_units.filter(mapping__starts_on__lt=ends_before)
    if other_plant_units.exists():
        raise EpiasError("epias_schedule_unit_scope_overlap", retryable=False)


def _save_units(
    mapping: OfficialScheduleMapping, confirmed: dict[OfficialScheduleUnitInput, EpiasScheduleUnit]
) -> None:
    names = {unit: (entry.name or "") for unit, entry in confirmed.items()}
    if any(len(name) > 300 for name in names.values()):
        raise EpiasError("invalid_epias_schema")
    OfficialScheduleUnit.objects.bulk_create(
        OfficialScheduleUnit(
            mapping=mapping,
            organization_id=unit.organization_id,
            uevcb_id=unit.uevcb_id,
            uevcb_eic=unit.uevcb_eic,
            name=names[unit],
        )
        for unit in sorted(confirmed)
    )


def configure_official_schedule(
    plant_id: int,
    *,
    actor: User,
    starts_on: date,
    ends_before: date | None,
    units: Sequence[OfficialScheduleUnitInput],
    measurement_basis: MeasurementBasis | None = None,
    client: EpiasClient | None = None,
    seconds: float | None = None,
) -> OfficialScheduleMapping:
    require_platform_admin(actor)
    plant = schedule_plants().select_related("region").get(pk=plant_id)
    _validate_units(units)
    if starts_on == date.max or (ends_before is not None and ends_before <= starts_on):
        raise EpiasError("invalid_epias_schedule_period", retryable=False)
    original_configuration_id = plant.current_configuration_id
    checked_code = production_plant_code(plant.pk)
    if checked_code is None:
        raise EpiasError("epias_schedule_identity_mismatch", retryable=False)

    def still_current() -> bool:
        return (
            schedule_plants()
            .filter(
                pk=plant.pk,
                region__revision=plant.region.revision,
            )
            .exists()
        )

    with manual_request(actor.pk, current=still_current) as (token, clock):
        provider = OfficialPublications(
            client or get_epias_client(),
            Acquisition(clock, token, repair=True),
            "console",
            may_be_empty=UNIT_LISTS,
        )
        deadline = None if seconds is None else monotonic() + seconds
        confirmed = _verify_units(provider, units, starts_on, deadline)
        _verify_manual_plant_catalogue(provider, checked_code, units, starts_on, deadline)
    ordered = tuple(sorted(units))
    with transaction.atomic():
        require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))
        Tenant.objects.select_for_update().get(pk=plant.region.tenant_id)
        Region.objects.select_for_update().get(pk=plant.region_id)
        plant = (
            schedule_plants()
            .select_related("region")
            .select_for_update(of=("self",))
            .get(pk=plant_id)
        )
        if not Plant.objects.filter(
            plan_matches_meter("", Value(checked_code, output_field=CharField())),
            pk=plant.pk,
        ).exists():
            raise EpiasError("epias_schedule_identity_mismatch", retryable=False)
        if plant.current_configuration_id != original_configuration_id:
            raise EpiasError("market_account_unavailable", retryable=False)
        _reject_shared_units(plant, ordered, starts_on, ends_before)
        matching = eligible_mappings().filter(plant=plant, source=OfficialScheduleSource.MANUAL)
        exact = matching.filter(starts_on=starts_on, ends_before=ends_before).first()
        if (
            exact is not None
            and exact.catalogue_contradicted_on is None
            and exact.measurement_basis == measurement_basis
            and exact.plant_eic == checked_code
            and mapping_units(exact) == ordered
        ):
            subscribe(exact)
            return exact
        overlapping = matching.filter(Q(ends_before__isnull=True) | Q(ends_before__gt=starts_on))
        if ends_before is not None:
            overlapping = overlapping.filter(starts_on__lt=ends_before)
        conflicts = list(overlapping.order_by("starts_on")[:2])
        if conflicts:
            previous = conflicts[0]
            if (
                len(conflicts) > 1
                or previous.ends_before is not None
                or previous.starts_on >= starts_on
            ):
                raise EpiasError("epias_schedule_mapping_overlap", retryable=False)
            _close_mapping(previous, starts_on, actor)
        mapping = OfficialScheduleMapping.objects.create(
            plant=plant,
            starts_on=starts_on,
            ends_before=ends_before,
            measurement_basis=measurement_basis,
            configured_by=actor,
            plant_eic=checked_code,
        )
        _save_units(mapping, confirmed)
        subscribe(mapping)
        knowledge = record_knowledge(plant.pk)
        for changed in [*conflicts, mapping]:
            record_mapping_state(knowledge, changed)
        record_plan_link_event(PlantEventAction.PLAN_LINK_STARTED, mapping, actor)
        if conflicts and ends_before is not None:
            resume_shadowed_schedule_jobs(plant.pk, ends_before, None, now=timezone.now())
    return mapping


def record_plan_link_event(
    action: PlantEventAction,
    mapping: OfficialScheduleMapping,
    actor: User | None,
    **details: object,
) -> None:
    verified = mapping.verified_revision
    record_plant_event(
        action,
        plant_id=mapping.plant_id,
        actor=actor,
        details={
            "mapping_id": mapping.pk,
            "source": mapping.source,
            "starts_on": mapping.starts_on.isoformat(),
            "ends_before": mapping.ends_before.isoformat() if mapping.ends_before else None,
            "revision": verified.revision if verified is not None else None,
            "measurement_basis": mapping.measurement_basis,
            **details,
        },
    )


def _close_mapping(
    mapping: OfficialScheduleMapping, ends_before: date, actor: User | None = None
) -> None:
    if mapping.starts_on < ends_before:
        mapping.ends_before = ends_before
        mapping.save(update_fields=("ends_before",))
    else:
        mapping.revoked_at = timezone.now()
        mapping.save(update_fields=("revoked_at",))
        OfficialSubscription.objects.filter(mapping=mapping, active=True).update(
            active=False, deactivated_at=mapping.revoked_at
        )
    record_plan_link_event(PlantEventAction.PLAN_LINK_ENDED, mapping, actor)


def _trusted_meter_revisions() -> QuerySet[EpiasConnectionRevision]:
    return EpiasConnectionRevision.objects.filter(
        connection__plant__in=schedule_plants(),
        connection__enabled=True,
        revision=F("connection__revision"),
        eic=F("connection__eic"),
        provider_plant_id=F("connection__provider_plant_id"),
    )


class UnitsNotListedError(EpiasError):
    """The day's organization lists name other units, but none of the plant's."""

    catalogue_after_day_end = False

    def __init__(self) -> None:
        super().__init__("epias_schedule_discovery_unmatched", retryable=False)


@dataclass(frozen=True)
class _PlantUnits:
    pms_id: int
    identities: frozenset[tuple[int, str]]
    # Units for the plant's own consumption file no plan unless the organizations' lists name them.
    own_need: frozenset[tuple[int, str]]


def _for_own_need(unit: EpiasScheduleUnit) -> bool:
    return "İÇ İHTİYAÇ" in (unit.name or "").replace("i", "İ").upper()


def _pms_identity(
    provider: EpiasClient | OfficialPublications,
    plant_eic: str,
    target_date: date,
    deadline: float | None,
) -> _PlantUnits:
    pms_id = provider.pms_plant_id(plant_eic, target_date, deadline=deadline)
    units = provider.pms_schedule_units(pms_id, target_date, deadline=deadline)
    if not units:
        raise EpiasError("epias_schedule_discovery_unmatched", retryable=False)
    identities = frozenset(
        (unit.id, unit.eic) for unit in units if unit.eic is not None and is_eic(unit.eic)
    )
    if (
        len(units) > MAX_SCHEDULE_UNITS
        or len(identities) != len(units)
        or len({identifier for identifier, _ in identities}) != len(units)
        or len({eic for _, eic in identities}) != len(units)
    ):
        raise EpiasError("epias_schedule_discovery_ambiguous", retryable=False)
    own_need = {unit.id for unit in units if _for_own_need(unit)}
    return _PlantUnits(
        pms_id, identities, frozenset(entry for entry in identities if entry[0] in own_need)
    )


def _discover_units(
    provider: EpiasClient | OfficialPublications,
    identities: Set[tuple[int, str]],
    target_date: date,
    deadline: float | None,
    own_need: Set[tuple[int, str]] = frozenset(),
) -> dict[OfficialScheduleUnitInput, EpiasScheduleUnit]:
    organizations = provider.schedule_organizations(target_date, deadline=deadline)
    expected_ids = {identifier for identifier, _ in identities}
    expected_eics = {eic for _, eic in identities}
    matches: dict[tuple[int, str], tuple[int, EpiasScheduleUnit]] = {}
    any_listed = False
    for offset in range(0, len(organizations), SCHEDULE_ORG_BATCH):
        group = organizations[offset : offset + SCHEDULE_ORG_BATCH]
        for organization_id, unit in provider.bulk_schedule_units(
            group, target_date, deadline=deadline
        ):
            any_listed = True
            if unit.id not in expected_ids and unit.eic not in expected_eics:
                continue
            if unit.eic is None:
                raise EpiasError("epias_schedule_discovery_ambiguous", retryable=False)
            key = unit.id, unit.eic
            if key not in identities or key in matches:
                raise EpiasError("epias_schedule_discovery_ambiguous", retryable=False)
            matches[key] = (organization_id, unit)
    if not matches or not identities - matches.keys() <= own_need:
        if any_listed and not matches:
            raise UnitsNotListedError
        raise EpiasError("epias_schedule_discovery_unmatched", retryable=False)
    return {
        OfficialScheduleUnitInput(organization_id, identifier, eic): unit
        for (identifier, eic), (organization_id, unit) in matches.items()
    }


def discover_official_schedule_mapping(
    connection_id: int,
    revision: int,
    *,
    now: datetime,
    client: EpiasClient | None = None,
    deadline: float | None = None,
    publication: SchedulePublication | None = None,
    refresh: bool = False,
) -> OfficialScheduleMapping | None:
    day = timezone.localdate(now, TIMEZONE)
    source = (
        _trusted_meter_revisions()
        .filter(connection_id=connection_id, revision=revision)
        .select_related("connection__plant__region")
        .first()
    )
    if source is None:
        return None
    plant = source.connection.plant
    current = preferred_schedule_mappings(eligible_mappings().filter(plant=plant), day).first()
    if current is not None and current.source == OfficialScheduleSource.MANUAL:
        return None
    if current is not None and current.verified_revision_id == source.pk:
        return current
    if OfficialScheduleMapping.objects.filter(removed_under(source.pk), plant=plant).exists():
        return None
    if deadline is None:
        deadline = monotonic() + DISCOVERY_SECONDS
    acquisition = (
        Acquisition(publication.clock, publication.token, repair=publication.repair)
        if publication
        else Acquisition(Clock(now), refresh=refresh, repair=True)
    )
    # Restoring a plant without a plan can also advance its meter revision.
    if revision > 1 and (
        current is not None
        or PlantCodeProposal.objects.filter(
            plant=plant, connected_revision=revision, manual_only=True
        ).exists()
    ):
        if publication:
            acquisition.refresh = not publication.repair
        acquisition.catalogue_since = source.connected_at
    provider = OfficialPublications(client or get_epias_client(), acquisition)
    listed = _pms_identity(provider, source.eic, day, deadline)
    units = _discover_units(provider, listed.identities, day, deadline, listed.own_need)
    return _publish_discovery(source, plant, day, listed.pms_id, units, publication)


def _lock_plan_scope(plant: Plant) -> None:
    Tenant.objects.select_for_update().filter(pk=plant.region.tenant_id).first()
    Region.objects.select_for_update().filter(pk=plant.region_id).first()
    Plant.objects.select_for_update().filter(pk=plant.pk).first()


def _automatic_period(
    automatic: QuerySet[OfficialScheduleMapping],
    of_other_plants: QuerySet[OfficialScheduleUnit],
    production_start: date,
    day: date,
) -> tuple[date, date | None]:
    # A mapping never changes its first day, so it covers what any first past day may ask for.
    # Before its production the plant has no forecast, and its units may be somebody else's.
    first = max(
        min(day - timedelta(days=AUTO_HISTORY_DAYS), oldest_first_day()),
        min(production_start, day),
    )
    last = None
    for starts_on, ends_before in (
        *automatic.values_list("starts_on", "ends_before"),
        *of_other_plants.values_list("mapping__starts_on", "mapping__ends_before"),
    ):
        if starts_on > day:
            last = starts_on if last is None else min(last, starts_on)
        elif ends_before is not None and ends_before <= day:
            first = max(first, ends_before)
    return first, last


@transaction.atomic
def _publish_discovery(
    source: EpiasConnectionRevision,
    plant: Plant,
    day: date,
    pms_id: int,
    units: dict[OfficialScheduleUnitInput, EpiasScheduleUnit],
    publication: SchedulePublication | None,
) -> OfficialScheduleMapping | None:
    if publication is not None and not publication.lock_permit():
        return None
    _lock_plan_scope(plant)
    if publication is not None and not publication.lock_current_job():
        return None
    if (
        not _trusted_meter_revisions()
        .filter(
            pk=source.pk,
            eic=source.eic,
            connection__plant__current_configuration_id=plant.current_configuration_id,
        )
        .exists()
        or OfficialScheduleMapping.objects.filter(removed_under(source.pk), plant=plant).exists()
    ):
        return None
    mappings = eligible_mappings().filter(plant=plant)
    current = (
        preferred_schedule_mappings(mappings, day)
        .select_related("plant", "verified_revision")
        .first()
    )
    identity = plan_identity(plant.pk, source.eic, (unit.uevcb_eic for unit in units))
    if current is not None:
        if current.source == OfficialScheduleSource.MANUAL:
            return None
        if current.verified_revision_id == source.pk:
            return current
        previous = current.verified_revision
        if previous is not None and continues_plan_link(current, source, identity):
            return _reverify(plant, current, previous, source, units, pms_id)
    if vetoed(plant, identity):
        raise EpiasError("epias_schedule_plan_link_revoked", retryable=False)
    if current is not None:
        _close_mapping(current, day)
    first, last = _automatic_period(
        mappings.filter(source=OfficialScheduleSource.EPIAS_PMS),
        _units_of_other_plants(plant, units),
        cast(PlantConfiguration, plant.current_configuration).production_start,
        day,
    )
    _reject_shared_units(plant, tuple(units), first, last)
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=first,
        ends_before=last,
        source=OfficialScheduleSource.EPIAS_PMS,
        connection_revision=source,
        verified_revision=source,
        plant_eic=source.eic,
        pms_plant_id=pms_id,
    )
    _save_units(mapping, units)
    subscribe(mapping)
    knowledge = record_knowledge(plant.pk)
    if current is not None:
        record_mapping_state(knowledge, current)
    record_mapping_state(knowledge, mapping)
    record_plan_link_event(PlantEventAction.PLAN_LINK_STARTED, mapping, None)
    return mapping


def _reverify(
    plant: Plant,
    current: OfficialScheduleMapping,
    previous: EpiasConnectionRevision,
    source: EpiasConnectionRevision,
    units: dict[OfficialScheduleUnitInput, EpiasScheduleUnit],
    pms_id: int,
) -> OfficialScheduleMapping:
    _reject_shared_units(plant, tuple(units), current.starts_on, current.ends_before)
    current.verified_revision = source
    current.save(update_fields=("verified_revision",))
    subscribe(current)
    record_mapping_state(record_knowledge(plant.pk), current, units=units, pms_id=pms_id)
    record_plan_link_event(
        PlantEventAction.PLAN_LINK_REVERIFIED,
        current,
        None,
        previous_revision=previous.revision,
    )
    return current


@transaction.atomic
def confirm_official_schedule_basis(
    mapping_id: int, *, actor: User, starts_on: date | None, measurement_basis: MeasurementBasis
) -> OfficialScheduleBasis:
    require_platform_admin(actor)
    require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))
    candidate = eligible_mappings().filter(pk=mapping_id).select_related("plant__region").first()
    if candidate is None:
        raise EpiasError("invalid_epias_schedule_period", retryable=False)
    Tenant.objects.select_for_update().filter(pk=candidate.plant.region.tenant_id).first()
    Region.objects.select_for_update().filter(pk=candidate.plant.region_id).first()
    Plant.objects.select_for_update().filter(pk=candidate.plant_id).first()
    mappings = eligible_mappings().filter(pk=mapping_id, source=OfficialScheduleSource.EPIAS_PMS)
    if starts_on is not None:
        mappings = mappings.filter(covers_day(starts_on))
    mapping = mappings.select_for_update(of=("self",)).first()
    if mapping is None:
        raise EpiasError("invalid_epias_schedule_period", retryable=False)
    first = mapping.starts_on if starts_on is None else starts_on
    # A value we set ourselves is no answer: a person's is stored even where it agrees.
    latest = (
        OfficialScheduleBasis.objects.filter(
            mapping=mapping, starts_on=first, confirmed_by__isnull=False
        )
        .order_by("-confirmed_at", "-pk")
        .first()
    )
    if latest is not None:
        if latest.measurement_basis == measurement_basis:
            return latest
        if starts_on is None:
            raise EpiasError("official_schedule_basis_confirmed", retryable=False)
    return _record_basis(mapping, first, measurement_basis, actor)


def set_unseen_plan_bases() -> None:
    """Nobody is asked what a plan measures while nobody outside Pyracast sees the plant: it is
    taken as net export at the meter, until a person answers."""
    unset = eligible_mappings().filter(
        ~Exists(OfficialScheduleBasis.objects.filter(mapping_id=OuterRef("pk"))),
        silent_by("plant__region", region_ids),
        source=OfficialScheduleSource.EPIAS_PMS,
    )
    for mapping in unset.select_related("plant__region").order_by("pk"):
        _set_unseen_basis(mapping)


@transaction.atomic
def _set_unseen_basis(candidate: OfficialScheduleMapping) -> None:
    _lock_plan_scope(candidate.plant)
    mapping = eligible_mappings().select_for_update(of=("self",)).filter(pk=candidate.pk).first()
    if mapping is None or mapping.basis_confirmations.exists():
        return
    _record_basis(mapping, mapping.starts_on, MeasurementBasis.NET_EXPORT, None)


def _record_basis(
    mapping: OfficialScheduleMapping,
    starts_on: date,
    measurement_basis: MeasurementBasis,
    actor: User | None,
) -> OfficialScheduleBasis:
    confirmation = OfficialScheduleBasis.objects.create(
        mapping=mapping,
        starts_on=starts_on,
        measurement_basis=measurement_basis,
        confirmed_by=actor,
        confirmed_at=timezone.now(),
    )
    record_plant_event(
        PlantEventAction.PLAN_BASIS_CONFIRMED,
        plant_id=mapping.plant_id,
        actor=actor,
        details={
            "mapping_id": mapping.pk,
            "starts_on": starts_on.isoformat(),
            "measurement_basis": measurement_basis,
        },
    )
    record_knowledge(mapping.plant_id, basis=confirmation)
    return confirmation


@transaction.atomic
def revoke_official_schedule(mapping_id: int, *, actor: User) -> bool:
    require_platform_admin(actor)
    require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))
    identity = (
        OfficialScheduleMapping.objects.filter(pk=mapping_id)
        .values_list("plant__region__tenant_id", "plant__region_id", "plant_id")
        .first()
    )
    if identity is None:
        return False
    tenant_id, region_id, plant_id = identity
    Tenant.objects.select_for_update().filter(pk=tenant_id).first()
    Region.objects.select_for_update().filter(pk=region_id).first()
    Plant.objects.select_for_update().filter(pk=plant_id).first()
    mapping = (
        OfficialScheduleMapping.objects.filter(pk=mapping_id, revoked_at__isnull=True)
        .select_related("verified_revision")
        .first()
    )
    if mapping is None:
        return False
    now = timezone.now()
    removed = [mapping]
    if mapping.source == OfficialScheduleSource.EPIAS_PMS:
        removal = mapping_plan_identity(mapping)
        removed = [
            candidate
            for candidate in OfficialScheduleMapping.objects.filter(
                plant_id=plant_id,
                source=OfficialScheduleSource.EPIAS_PMS,
                plant_eic=mapping.plant_eic,
                revoked_at__isnull=True,
            )
            .select_related("verified_revision")
            .prefetch_related("units")
            .order_by("pk")
            if mapping_plan_identity(candidate) == removal
        ]
    OfficialSubscription.objects.filter(mapping__in=removed, active=True).update(
        active=False, deactivated_at=now
    )
    knowledge = record_knowledge(plant_id)
    for row in removed:
        row.revoked_at = now
        row.revoked_by = actor
        row.save(update_fields=("revoked_at", "revoked_by"))
        record_mapping_state(knowledge, row)
        record_plan_link_event(PlantEventAction.PLAN_LINK_REVOKED, row, actor)
    if mapping.source == OfficialScheduleSource.MANUAL:
        resume_shadowed_schedule_jobs(plant_id, mapping.starts_on, mapping.ends_before, now=now)
    return True


def _mapping_source_current(mapping: OfficialScheduleMapping) -> bool:
    revision_id = mapping.verified_revision_id
    if revision_id is None:
        return mapping.source == OfficialScheduleSource.MANUAL
    return (
        _trusted_meter_revisions()
        .filter(
            pk=revision_id,
            connection__plant_id=mapping.plant_id,
            eic=mapping.plant_eic,
        )
        .exists()
    )


def read_official_schedule(
    mapping: OfficialScheduleMapping,
    target_date: date,
    provider: EpiasClient | OfficialPublications,
    deadline: float | None,
) -> ScheduleRead:
    units = mapping_units(mapping)
    _validate_units(units)
    pms_id = None
    dated_units = units
    catalogue_code = (
        mapping.plant_eic if mapping.source == OfficialScheduleSource.EPIAS_PMS else None
    )
    if catalogue_code is None:
        _verify_manual_plant_catalogue(provider, mapping.plant_eic, units, target_date, deadline)
        _verify_units(provider, units, target_date, deadline)
    else:
        if deadline is None:
            deadline = monotonic() + DISCOVERY_SECONDS
        try:
            listed = _pms_identity(provider, catalogue_code, target_date, deadline)
        except EpiasError as error:
            unlisted = str(error) == "epias_schedule_discovery_unmatched"
            if unlisted and error.call == EpiasCall.PLANT_LIST:
                # The plant list drops rows without an EIC, so the organizations' lists decide.
                linked = {(unit.uevcb_id, unit.uevcb_eic) for unit in units}
                _discover_units(provider, linked, target_date, deadline)
            raise
        pms_id = listed.pms_id
        linked_identity = mapping_plan_identity(mapping)
        if linked_identity not in {
            plan_identity(mapping.plant_id, catalogue_code, (eic for _, eic in identities))
            for identities in (listed.identities, listed.identities - listed.own_need)
        }:
            raise EpiasError("epias_schedule_identity_mismatch", retryable=False)
        verified = _discover_units(
            provider, listed.identities, target_date, deadline, listed.own_need
        )
        dated_by_eic = {unit.uevcb_eic: unit for unit in verified}
        if plan_identity(mapping.plant_id, catalogue_code, dated_by_eic) != linked_identity:
            raise EpiasError("epias_schedule_identity_mismatch", retryable=False)
        dated_units = tuple(dated_by_eic[unit.uevcb_eic] for unit in units)
    _validate_units(dated_units)
    if isinstance(provider, OfficialPublications):
        editions = provider.plans(
            tuple(
                UnitIdentity(unit.organization_id, unit.uevcb_id, unit.uevcb_eic)
                for unit in dated_units
            ),
            target_date,
            deadline,
        )
        now = provider.acquisition.clock.now()
        read_days = (
            tuple(as_day(ed) for ed in editions)
            if editions
            else tuple(
                OfficialKgupDay(unit.organization_id, unit.uevcb_id, target_date, now, (), 0, ())
                for unit in dated_units
            )
        )
        return ScheduleRead(
            mapping,
            target_date,
            units,
            dated_units,
            read_days,
            pms_id,
            editions=editions,
        )
    days = tuple(
        provider.first_kgup(unit.organization_id, unit.uevcb_id, target_date, deadline=deadline)
        for unit in dated_units
    )
    return ScheduleRead(mapping, target_date, units, dated_units, days, pms_id)


def current_schedule_mapping(plant_id: int, target_date: date) -> OfficialScheduleMapping | None:
    mapping = (
        preferred_schedule_mappings(eligible_mappings(), target_date)
        .filter(plant_id=plant_id)
        .select_related("plant")
        .first()
    )
    return mapping if mapping is not None and _mapping_source_current(mapping) else None


def _manual_catalogue_since(mapping: OfficialScheduleMapping, day: date) -> datetime | None:
    start, end = kgup_day_bounds(day)
    # A daily plan can run before the queued reconnect verifies the new meter revision.
    queued = EicVerification.objects.filter(
        lookup__plant_id=mapping.plant_id,
        expected_eic=mapping.plant_eic,
        action=VerificationAction.RECONNECT,
        lookup__proposed_at__gte=start,
        lookup__proposed_at__lt=end,
    ).values_list("lookup__proposed_at", flat=True)
    connected = (
        _trusted_meter_revisions()
        .filter(
            connection__plant_id=mapping.plant_id,
            revision__gt=1,
            eic=mapping.plant_eic,
            connected_at__gte=start,
            connected_at__lt=end,
        )
        .values_list("connected_at", flat=True)
    )
    return queued.union(connected, all=True).order_by("-lookup__proposed_at").first()


def collect_official_schedule(
    mapping_id: int,
    target_date: date,
    *,
    client: EpiasClient | None = None,
    deadline: float | None = None,
    publication: SchedulePublication | None = None,
    refresh: bool = False,
) -> ScheduleReceipt | None:
    if target_date > timezone.localdate(
        publication.clock.now() if publication else timezone.now(), timezone=TIMEZONE
    ):
        raise EpiasError("invalid_epias_schedule_period", retryable=False)
    mapping = (
        preferred_schedule_mappings(eligible_mappings(), target_date)
        .filter(pk=mapping_id)
        .select_related("plant")
        .first()
    )
    if mapping is None or not _mapping_source_current(mapping):
        raise EpiasError("epias_schedule_mapping_unavailable", retryable=False)
    if mapping.catalogue_contradicted_on is not None:
        raise CatalogueContradictionError
    reconcile_subscriptions(
        publication.clock.now() if publication else timezone.now(), mapping_id=mapping.pk
    )
    acquisition = (
        Acquisition(
            publication.clock,
            publication.token,
            publication.refresh,
            publication.repair,
            observed_since=publication.recheck_requested_at or publication.repair_requested_at,
        )
        if publication
        else Acquisition(Clock(timezone.now()), refresh=refresh)
    )
    if mapping.source == OfficialScheduleSource.MANUAL:
        acquisition.catalogue_since = _manual_catalogue_since(mapping, target_date)
    provider = OfficialPublications(
        client or get_epias_client(),
        acquisition,
        publication.purpose if publication else "repair" if refresh else "history",
        # A manual link also serves a plant whose units the market does not list.
        may_be_empty=frozenset({EpiasCall.UNITS_BY_PLANT})
        if mapping.source == OfficialScheduleSource.MANUAL
        else frozenset(),
        months=publication.months if publication else None,
    )
    try:
        read = read_official_schedule(mapping, target_date, provider, deadline)
    except UnitsNotListedError as error:
        _, end = kgup_day_bounds(target_date)
        error.catalogue_after_day_end = acquisition.catalogues_started_since(end)
        raise
    except CatalogueContradictionError:
        _record_catalogue_contradiction(mapping, target_date, publication)
        raise
    except EpiasError as error:
        if str(error) == "market_request_cancelled":
            raise EpiasError("epias_schedule_mapping_unavailable", retryable=False) from error
        raise
    finally:
        if publication:
            publication.retry_at = acquisition.retry_at
    return _publish_schedule(read, publication)


def _lock_preferred_mapping(
    mapping: OfficialScheduleMapping, target_date: date, publication: SchedulePublication | None
) -> OfficialScheduleMapping | None:
    if publication is not None and not publication.lock_permit():
        raise EpiasError("epias_schedule_mapping_unavailable", retryable=False)
    Region.objects.select_for_update().filter(pk=mapping.plant.region_id).first()
    Plant.objects.select_for_update().filter(pk=mapping.plant_id).first()
    return (
        preferred_schedule_mappings(eligible_mappings(), target_date)
        .filter(pk=mapping.pk)
        .select_for_update(of=("self",))
        .first()
    )


@transaction.atomic
def _record_catalogue_contradiction(
    mapping: OfficialScheduleMapping,
    target_date: date,
    publication: SchedulePublication | None,
) -> None:
    current = _lock_preferred_mapping(mapping, target_date, publication)
    if (
        current is None
        or current.source != OfficialScheduleSource.MANUAL
        or (publication is not None and not publication.lock_current_job())
    ):
        raise EpiasError("epias_schedule_mapping_unavailable", retryable=False)
    if current.catalogue_contradicted_on is None:
        current.catalogue_contradicted_on = target_date
        current.save(update_fields=("catalogue_contradicted_on",))
        record_mapping_state(record_knowledge(current.plant_id), current)


def _snapshot(
    read: ScheduleRead,
    plan: CoherentPlan,
    series: list[dict[str, object]],
    retrieved_at: datetime,
    digest: str,
) -> OfficialScheduleSnapshot:
    snapshot = OfficialScheduleSnapshot.objects.create(
        mapping=read.mapping,
        target_date=read.target_date,
        retrieved_at=retrieved_at,
        content_sha256=digest,
        unit_series=[
            item | {"retrieved_at": day.retrieved_at.isoformat()}
            for item, day in zip(series, read.days, strict=True)
        ],
    )
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(snapshot=snapshot, interval_start=stamp, planned_mwh=total)
        for stamp, total in plan.hours.items()
    )
    return snapshot


def _save_publication(
    read: ScheduleRead, plan: CoherentPlan | WithheldPlan, recheck: datetime | None
) -> ScheduleReceipt:
    series = unit_series(read)
    digest = series_digest(read, series)
    retrieved = max(day.retrieved_at for day in read.days)
    outcome = "coherent" if isinstance(plan, CoherentPlan) else "withheld"
    edition = plan.edition if isinstance(plan, CoherentPlan) else ""
    latest = (
        read.mapping.receipts.filter(target_date=read.target_date, completeness="complete")
        .order_by("-knowledge__sequence", "-pk")
        .first()
    )
    snapshot = None
    unchanged = False
    if latest:
        unchanged = (latest.content_sha256, latest.outcome, latest.proof_edition) == (
            digest,
            outcome,
            edition,
        )
        same_editions = set(latest.inputs.values_list("edition_id", flat=True)) == {
            edition.pk for edition in read.editions
        }
        if (
            unchanged
            and same_editions
            and (recheck is None or recheck == latest.recheck_requested_at)
        ):
            return latest
    if isinstance(plan, CoherentPlan):
        snapshot = (
            latest.snapshot
            if latest and unchanged
            else _snapshot(read, plan, series, retrieved, digest)
        )
    knowledge = record_knowledge(read.mapping.plant_id)
    if read.pms_id is not None:
        record_mapping_state(
            knowledge,
            read.mapping,
            units=read.dated_units,
            pms_id=read.pms_id,
        )
    receipt = ScheduleReceipt.objects.create(
        knowledge=knowledge,
        mapping=read.mapping,
        target_date=read.target_date,
        snapshot=snapshot,
        completeness="complete",
        outcome=outcome,
        proof_kind=("attested_edition" if edition else "single_response")
        if snapshot
        else "unproven",
        proof_edition=edition,
        retrieved_at=retrieved,
        content_sha256=digest,
        unchanged=unchanged,
        recheck_requested_at=recheck,
        unit_evidence=[evidence(read, i) for i in range(len(read.days))],
    )
    OfficialInput.objects.bulk_create(
        OfficialInput(
            receipt=receipt,
            edition=item,
            uevcb_eic=unit.uevcb_eic,
            organization_id=unit.organization_id,
            uevcb_id=unit.uevcb_id,
        )
        for unit, item in zip(read.dated_units, read.editions, strict=True)
    )
    return receipt


class CapacityRefusalError(EpiasError):
    def __init__(self, configuration: PlantConfiguration) -> None:
        super().__init__("epias_energy_implausible", retryable=False, call=EpiasCall.PLAN)
        self.configuration_id = configuration.pk
        self.capacity_id = current_capacity(configuration.plant_id).pk


@transaction.atomic
def _publish_schedule(
    read: ScheduleRead, publication: SchedulePublication | None
) -> ScheduleReceipt | None:
    mapping = read.mapping
    current = _lock_preferred_mapping(mapping, read.target_date, publication)
    if (
        current is None
        or current.measurement_basis != mapping.measurement_basis
        or mapping_units(current) != read.units
        or current.plant.current_configuration_id != mapping.plant.current_configuration_id
        or current.verified_revision_id != mapping.verified_revision_id
        or not _mapping_source_current(current)
        or (publication is not None and not publication.lock_current_job())
    ):
        raise EpiasError("epias_schedule_mapping_unavailable", retryable=False)
    if current.catalogue_contradicted_on is not None:
        raise CatalogueContradictionError
    if any(
        OfficialEdition.objects.filter(
            scope_key=edition.scope_key, edition_number__gt=edition.edition_number
        ).exists()
        for edition in read.editions
    ):
        raise EpiasError("official_edition_superseded", retryable=True)
    configuration = current.plant.current_configuration
    try:
        plan = validated_plan_publication(read, configuration)
    except EpiasError as error:
        if configuration and str(error) == "epias_energy_implausible":
            raise CapacityRefusalError(configuration) from error
        raise
    if isinstance(plan, UnpublishedPlan):
        return None
    if isinstance(plan, CoherentPlan):
        OfficialScheduleJob.objects.filter(
            mapping__plant_id=current.plant_id,
            capacity_refused_at__isnull=False,
            target_date__lte=read.target_date,
        ).update(
            capacity_refused_at=None,
            capacity_refused_configuration=None,
            capacity_refused_capacity=None,
        )
    return _save_publication(
        replace(read, mapping=current),
        plan,
        publication.recheck_requested_at if publication else None,
    )


def official_schedule_configured(plant: Plant, *, known_by: datetime | None = None) -> bool:
    return known_mappings(plant, known_by).exists()


def official_schedule_spans(
    plant: Plant, *, known_by: datetime | None = None
) -> tuple[tuple[date, date | None], ...]:
    return tuple(known_mappings(plant, known_by).values_list("mapping__starts_on", "ends_before"))


def production_plant_code_expression(plant: str = "") -> Coalesce:
    # A configuration's code is the code its readings and entries were measured under because a new
    # code run makes a new configuration.
    path = f"{plant}__" if plant else ""
    enabled = EpiasConnection.objects.filter(plant_id=OuterRef(f"{path}pk"), enabled=True)
    return Coalesce(Subquery(enabled.values("eic")[:1]), F(f"{path}current_configuration__eic"))


def production_plant_code(plant_id: int) -> str | None:
    code: str | None = (
        Plant.objects.filter(pk=plant_id)
        .values_list(production_plant_code_expression(), flat=True)
        .get()
    )
    return code


def plan_matches_meter(plant_path: str, checked_code: BaseExpression | Combinable) -> Q:
    meter = production_plant_code_expression(plant_path)
    return Q(IsNull(checked_code, False), IsNull(meter, False), Exact(checked_code, meter))


class ScheduleHourScope(TypedDict):
    active_basis: str | None
    matches_meter: bool


def official_schedule_rows(
    plant: Plant, start: datetime, end: datetime, *, known_by: datetime | None = None
) -> QuerySet[WithAnnotations[OfficialScheduleHour, ScheduleHourScope]]:
    if timezone.is_naive(start) or timezone.is_naive(end):
        raise ValueError("Expected a timezone-aware interval")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if start >= end:
        raise ValueError("Expected a nonempty interval")
    if known_by is not None and timezone.is_naive(known_by):
        raise ValueError("Expected a timezone-aware retrieval cutoff")
    receipts = decision_receipts(
        plant,
        ScheduleReceipt.objects.filter(
            target_date__gte=start.astimezone(TIMEZONE).date(),
            target_date__lte=(end - HOUR).astimezone(TIMEZONE).date(),
        ),
        known_by,
    )
    snapshot_ids = receipts.values("snapshot_id")
    known = available_knowledge(plant, known_by)
    meter = Subquery(
        known.order_by("-available_at", "-sequence", "-pk").values("comparison_eic")[:1]
    )
    confirmations = standing_basis_confirmations().filter(
        mapping_id=OuterRef("snapshot__mapping_id"),
        starts_on__lte=OuterRef("snapshot__target_date"),
        knowledge__in=known,
    )
    known_basis = confirmations.order_by("-starts_on", "-confirmed_at", "-pk").values(
        "measurement_basis"
    )[:1]
    return (
        OfficialScheduleHour.objects.filter(
            interval_start__gte=start,
            interval_start__lte=end - HOUR,
            snapshot__in=Subquery(snapshot_ids),
        )
        .annotate(
            active_basis=Coalesce(Subquery(known_basis), F("snapshot__mapping__measurement_basis")),
            matches_meter=Case(
                When(
                    Exact(F("snapshot__mapping__plant_eic"), meter),
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .order_by("interval_start")
    )


def official_schedule_hours(
    plant: Plant, start: datetime, end: datetime, *, known_by: datetime | None = None
) -> list[OfficialPlanHour]:
    hours = official_schedule_rows(plant, start, end, known_by=known_by).values_list(
        "interval_start",
        "planned_mwh",
        "snapshot__retrieved_at",
        "active_basis",
        "snapshot_id",
        "snapshot__mapping_id",
        "matches_meter",
    )
    return [
        OfficialPlanHour(
            interval_start=stamp,
            interval_end=stamp + HOUR,
            planned_mwh=energy,
            retrieved_at=retrieved_at,
            measurement_basis=MeasurementBasis(basis) if basis is not None else None,
            snapshot_id=snapshot_id,
            mapping_id=mapping_id,
            matches_meter=matches_meter,
        )
        for (
            stamp,
            energy,
            retrieved_at,
            basis,
            snapshot_id,
            mapping_id,
            matches_meter,
        ) in hours
    ]
