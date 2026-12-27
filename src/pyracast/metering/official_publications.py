from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import Any

from pyracast.epias import (
    SCHEDULE_ORG_BATCH,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
    EpiasPmsPlant,
    EpiasScheduleUnit,
    matching_pms_plant,
    publication_digest,
)
from pyracast.metering.market_admission import (
    account_paused,
    next_unit_turn,
    provider_cooldown,
)
from pyracast.metering.official_acquisition import IDENTITY, Acquisition, Scope
from pyracast.metering.official_evidence import Evidence, UnitIdentity, unit_evidence
from pyracast.metering.official_publication_models import OfficialEdition, OfficialResource
from pyracast.metering.official_subscriptions import streams
from pyracast.metering.plan_months import PlanMonths

UNIT_LISTS = frozenset({EpiasCall.UNITS_BY_PLANT, EpiasCall.UNITS_BY_ORG})


@dataclass(frozen=True, slots=True)
class OfficialPublications:
    provider: EpiasClient
    acquisition: Acquisition
    purpose: str = "catalogue"
    # Unit lists whose emptiness answers this caller's question instead of being a fault.
    may_be_empty: frozenset[EpiasCall] = frozenset()
    months: PlanMonths | None = None

    def _catalogue(self, scope: Scope, deadline: float | None) -> list[Any]:
        provider = self.provider
        day, params = scope.day, scope.params
        if scope.product == "plant_list":
            rows = provider.pms_plants(day, deadline=deadline)
            return [asdict(row) for row in sorted(rows, key=lambda item: (item.id, item.eic))]
        if scope.product == "organization_list":
            return sorted(provider.schedule_organizations(day, deadline=deadline))
        if scope.product == "unit_check":
            entries = provider.bulk_schedule_units(
                tuple(params["organization_ids"]), day, deadline=deadline
            )
            return [
                [org, asdict(unit)]
                for org, unit in sorted(
                    entries, key=lambda item: (item[0], item[1].id, item[1].eic or "")
                )
            ]
        if scope.product == "units_by_plant":
            units = provider.pms_schedule_units(params["pms_plant_id"], day, deadline=deadline)
        else:
            units = provider.schedule_units(params["organization_id"], day, deadline=deadline)
        return [asdict(row) for row in sorted(units, key=lambda u: (u.id, u.eic or ""))]

    def catalogue(self, scope: Scope, deadline: float | None) -> list[Any]:
        call = EpiasCall(scope.product)

        def read() -> Evidence | None:
            payload = self._catalogue(scope, deadline)
            # Callers share an answer but not what an empty one means, so none is stored.
            if not payload and call in UNIT_LISTS:
                return None
            return Evidence(payload, self.acquisition.clock.now(), (publication_digest(payload),))

        purpose = self.purpose if self.purpose in ("console", "recheck") else "catalogue"
        edition = self.acquisition.acquire(scope, purpose, read)
        if edition is None and call not in self.may_be_empty:
            raise EpiasError("epias_request_failed", call=call, received=True)
        return list(edition.payload) if edition else []

    def pms_plant_id(
        self, plant_eic: str, target_date: date, *, deadline: float | None = None
    ) -> int:
        rows = self.catalogue(Scope("plant_list", target_date, {}), deadline)
        return matching_pms_plant(tuple(EpiasPmsPlant(**row) for row in rows), plant_eic)

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        rows = self.catalogue(
            Scope("units_by_plant", target_date, {"pms_plant_id": pms_plant_id}), deadline
        )
        return tuple(EpiasScheduleUnit(**row) for row in rows)

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        rows = self.catalogue(
            Scope("units_by_org", target_date, {"organization_id": organization_id}), deadline
        )
        return tuple(EpiasScheduleUnit(**row) for row in rows)

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        return tuple(self.catalogue(Scope("organization_list", target_date, {}), deadline))

    def bulk_schedule_units(
        self, organization_ids: tuple[int, ...], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        ids = sorted(set(organization_ids))
        if not 1 <= len(ids) <= SCHEDULE_ORG_BATCH:
            raise EpiasError("invalid_epias_schedule_identity", retryable=False)
        rows = self.catalogue(Scope("unit_check", target_date, {"organization_ids": ids}), deadline)
        return tuple((org, EpiasScheduleUnit(**row)) for org, row in rows)

    def resolve(
        self, resource: OfficialResource, day: date, deadline: float | None
    ) -> UnitIdentity:
        eic = resource.uevcb_eic
        if org := resource.last_org_id:
            # The unit may have left its organization, which then lists none.
            last = replace(self, may_be_empty=frozenset({EpiasCall.UNITS_BY_ORG}))
            units = last.schedule_units(org, day, deadline=deadline)
            matches = [u for u in units if u.eic == eic]
            if len(matches) == 1:
                return UnitIdentity(org, matches[0].id, eic)
            if matches:
                raise EpiasError(IDENTITY, retryable=False, call=EpiasCall.UNITS_BY_ORG)
        organizations = self.schedule_organizations(day, deadline=deadline)
        rows = [
            (identifier, entry)
            for offset in range(0, len(organizations), SCHEDULE_ORG_BATCH)
            for identifier, entry in self.bulk_schedule_units(
                organizations[offset : offset + SCHEDULE_ORG_BATCH], day, deadline=deadline
            )
        ]
        found = [(identifier, entry.id) for identifier, entry in rows if entry.eic == eic]
        if len(found) != 1 or sum(entry.id == found[0][1] for _, entry in rows) != 1:
            raise EpiasError(IDENTITY, retryable=False, call=EpiasCall.UNIT_CHECK)
        return UnitIdentity(*found[0], eic)

    def plans(
        self, identities: tuple[UnitIdentity, ...], day: date, deadline: float | None
    ) -> tuple[OfficialEdition, ...]:
        by_unit: dict[str, OfficialEdition] = {}
        failure = None
        for index, identity in enumerate(identities):
            if index and self.acquisition.token:
                next_unit_turn(self.acquisition.token, self.acquisition.clock.now())
            try:
                result = self.plan(identity, day, deadline)
            except EpiasError as error:
                pause, _ = provider_cooldown(self.acquisition.clock.now(), error)
                if (
                    pause
                    or account_paused(self.acquisition.clock.now())
                    or isinstance(error, EpiasCredentialsError)
                    or str(error) == "epias_deadline_exceeded"
                    or str(error).startswith("market_")
                ):
                    raise
                if failure is None:
                    failure = error
            else:
                if result:
                    by_unit[identity.uevcb_eic] = result
        if failure:
            raise failure
        if by_unit and len(by_unit) != len(identities):
            raise EpiasError("epias_official_schedule_partial")
        return tuple(by_unit[identity.uevcb_eic] for identity in identities) if by_unit else ()

    def plan(
        self, identity: UnitIdentity, day: date, deadline: float | None
    ) -> OfficialEdition | None:
        resource = streams().get(uevcb_eic=identity.uevcb_eic)

        def read() -> Evidence | None:
            answer = None
            if self.months is not None:
                today = self.acquisition.clock.now().astimezone(TIMEZONE).date()
                answer = self.months.day(self.provider, resource, identity, day, today, deadline)
            if answer is None:
                answer = self.provider.first_kgup(
                    identity.organization_id, identity.uevcb_id, day, deadline=deadline
                )
            return unit_evidence(answer, identity, day)

        result = self.acquisition.acquire(Scope.plan(resource, day), self.purpose, read, identity)
        if result and (result.organization_id, result.uevcb_id, result.uevcb_eic) != (
            identity.organization_id,
            identity.uevcb_id,
            identity.uevcb_eic,
        ):
            raise EpiasError(IDENTITY, retryable=False)
        return result
