from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import pytest

from pyracast import provider_retry
from pyracast.epias import (
    TIMEZONE,
    EpiasClient,
    EpiasError,
    EpiasPmsPlant,
    EpiasScheduleUnit,
    OfficialKgupDay,
    OfficialKgupHour,
)
from pyracast.metering import official_schedules
from pyracast.metering.models import OfficialScheduleMapping
from pyracast.metering.official_schedule_scheduler import DAY
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    configure_official_schedule,
)
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.official_schedule import single_page_kgup_day
from tests.support.plant_operations import make_plant

if TYPE_CHECKING:
    from pyracast.epias import EpiasCall

TODAY = NOW.astimezone(TIMEZONE).date()
EVENING = datetime.combine(TODAY, datetime.max.time().replace(microsecond=0), TIMEZONE)
MIDNIGHT = datetime.combine(TODAY + DAY, datetime.min.time(), TIMEZONE)
UNIT = OfficialScheduleUnitInput(31, 841, "40W000000000841Z")
MOVED_UNIT = OfficialScheduleUnitInput(31, 999, "40W000000000999Z")


def refused(call: str, status: int) -> EpiasError:
    return EpiasError(
        "epias_request_failed",
        retryable=provider_retry.retryable_status(status) or status == 401,
        http_status=status,
        call=cast("EpiasCall", call),
    )


class JobProvider(EpiasClient):
    def __init__(self) -> None:
        self.calls: list[tuple[str, date]] = []
        self.refusals: dict[str, EpiasError] = {}
        self.requests: list[date] = []
        self.retrieved_at = NOW
        self.revision: str | None = None
        self.result = Decimal("0")
        self.available_hours = 24
        self.before_reply: Callable[[], None] = lambda: None
        self.error: EpiasError | None = None
        self.catalog_error: EpiasError | None = None
        self.discovery_days: list[date] = []
        self.changed_days: set[date] = set()
        self.organization_lookups = 0
        self.known_units: tuple[OfficialScheduleUnitInput, ...] = (UNIT,)
        self.before_discovery: Callable[[], None] = lambda: None

    def schedule_units(
        self, organization_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self._record_call("units_by_org", target_date)
        return self._catalog(organization_id)

    def _catalog(self, organization_id: int) -> tuple[EpiasScheduleUnit, ...]:
        if self.catalog_error is not None:
            raise self.catalog_error
        assert organization_id == UNIT.organization_id
        return tuple(
            EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block")
            for unit in self.known_units
        )

    def pms_plants(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasPmsPlant, ...]:
        self._record_call("plant_list", target_date)
        self.discovery_days.append(target_date)
        self.before_discovery()
        if self.catalog_error is not None:
            raise self.catalog_error
        return (
            EpiasPmsPlant(22, "40X000000000001R"),
            EpiasPmsPlant(22, "40W000000000788C"),
            EpiasPmsPlant(23, "40W000000000789C"),
        )

    def pms_schedule_units(
        self, pms_plant_id: int, target_date: date, *, deadline: float | None = None
    ) -> tuple[EpiasScheduleUnit, ...]:
        self._record_call("units_by_plant", target_date)
        if pms_plant_id == 23:
            unit = UNIT
        else:
            assert pms_plant_id == 22
            unit = MOVED_UNIT if target_date in self.changed_days else UNIT
        return (EpiasScheduleUnit(unit.uevcb_id, unit.uevcb_eic, "Verified solar block"),)

    def schedule_organizations(
        self, target_date: date, *, deadline: float | None = None
    ) -> tuple[int, ...]:
        self._record_call("organization_list", target_date)
        self.organization_lookups += 1
        return (UNIT.organization_id,)

    def bulk_schedule_units(
        self, organization_ids: Sequence[int], target_date: date, *, deadline: float | None = None
    ) -> tuple[tuple[int, EpiasScheduleUnit], ...]:
        self._record_call("unit_check", target_date)
        return tuple(
            (identifier, unit)
            for identifier in organization_ids
            for unit in self._catalog(identifier)
        )

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        self._record_call("plan", target_date)
        self.requests.append(target_date)
        self.before_reply()
        if self.error is not None:
            raise self.error
        midnight = datetime.combine(target_date, datetime.min.time(), TIMEZONE).astimezone(UTC)
        return single_page_kgup_day(
            organization_id,
            uevcb_id,
            target_date,
            self.retrieved_at,
            tuple(
                OfficialKgupHour(midnight + timedelta(hours=hour), self.result)
                for hour in range(self.available_hours)
            ),
            revision=self.revision,
        )

    def _record_call(self, call: str, target_date: date) -> None:
        self.calls.append((call, target_date))
        if call in self.refusals:
            raise self.refusals[call]


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, JobProvider]:
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    return system, plant, provider


def manual_mapping(
    system: System, plant: Plant, unit: OfficialScheduleUnitInput = UNIT
) -> OfficialScheduleMapping:
    return configure_official_schedule(
        plant.pk,
        actor=system.admin,
        starts_on=TODAY - 6 * DAY,
        ends_before=None,
        units=(unit,),
    )


class Bulk(JobProvider):
    def __init__(self) -> None:
        super().__init__()
        self.known_units = (UNIT, MOVED_UNIT)
        self.sent: list[dict[str, Any]] = []
        self.count = 24
        self.value = 9
        self.org: int | None = 31
        self.change: dict[str, object] = {}
        self.truncated = False
        self.empty = False

    def _data(
        self,
        endpoint: str,
        body: dict[str, Any] | None = None,
        deadline: float | None = None,
        *,
        call: EpiasCall,
        base: str = "",
        evidence: list[Any] | None = None,
    ) -> dict[str, object]:
        assert endpoint == "dpp-bulk"
        assert body
        self.sent.append(body)
        self.before_reply()
        if self.error:
            raise self.error
        items = [
            {
                **({"orgId": self.org} if self.org else {}),
                "uevcbId": unit,
                "uevcbName": f"Solar {unit}",
                "ruzgar": 0,
                "time": f"{hour:02}:00",
                "date": body["date"],
                "toplam": None if self.empty else self.value if hour else 0,
                "gunes": None if self.empty else self.value if hour else 0,
            }
            for unit in body["uevcbIds"]
            for hour in range(self.count if unit == UNIT.uevcb_id else 24)
        ]
        if items:
            items[0].update(self.change)
        return {"items": items, "page": {"total": len(items) + 1} if self.truncated else None}
