"""Recorded figures of whole-day partial losses. Stored forecasts carry these digests, so a change
here breaks the replay, the assumed state on every screen and the mails of issues already made."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

import pytest

from pyracast.incidents.capacity_in_service import (
    capacity_in_service,
    dated_facts_in_service,
)
from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.plants.capacity import Row, covering
from pyracast.plants.models import MeasurementBasis

ISTANBUL = "Europe/Istanbul"
BERLIN = "Europe/Berlin"
FIRST = date(2026, 3, 8)
SITE = Row(1, FIRST, 99.85, 130.48, 28)


def loss(
    first: date, back: date | None, *stations: int, panels: float | None = None, zone: str
) -> PartialOutage:
    return PartialOutage(
        local_day_bounds(first, zone)[0],
        None if back is None else local_day_bounds(back, zone)[0],
        frozenset(stations),
        panels,
    )


@dataclass(frozen=True)
class Case:
    rows: tuple[Row, ...]
    losses: tuple[PartialOutage, ...]
    dc_mw: list[tuple[date, float]]
    digest: str
    zone: str = ISTANBUL
    basis: MeasurementBasis = MeasurementBasis.NET_EXPORT


def hours_after_midnight(day: date, hours: int) -> datetime:
    return local_day_bounds(day, ISTANBUL)[0] + timedelta(hours=hours)


CASES = {
    "no-loss": Case(
        (SITE,),
        (),
        [(FIRST, 130.48)],
        "cb04c8abeabd1b176be823d54a4b650e2ad47e3161f4a4483fd9aa06034ecd32",
    ),
    "overlapping-stations-under-a-panel-total": Case(
        (SITE,),
        (
            loss(date(2026, 7, 18), date(2026, 12, 14), 4, zone=ISTANBUL),
            loss(date(2026, 10, 25), date(2026, 12, 10), 4, 10, zone=ISTANBUL),
            loss(date(2026, 10, 25), date(2026, 12, 12), 12, zone=ISTANBUL),
            loss(date(2026, 12, 7), None, panels=122, zone=ISTANBUL),
        ),
        [
            (FIRST, 130.48),
            (date(2026, 7, 18), 125.81999999999998),
            (date(2026, 10, 25), 116.49999999999999),
            (date(2026, 12, 10), 121.15999999999998),
            (date(2026, 12, 12), 122),
        ],
        "6855f4a78d76783605388490e97a395f538886e0ae65e63892e8948ad4b64227",
    ),
    "capacity-changes-under-open-losses": Case(
        (
            Row(1, FIRST, 99.85, 130.48, 28, inverter_capacity_mw=90),
            Row(2, date(2026, 6, 1), 99.85, 141.7, 28, inverter_capacity_mw=98.4),
            Row(3, date(2026, 9, 1), 104.5, 141.7, 30, inverter_capacity_mw=98.4),
        ),
        (
            loss(date(2026, 5, 20), date(2026, 9, 1), 1, 2, 3, zone=ISTANBUL),
            loss(date(2026, 5, 25), None, panels=125.5, zone=ISTANBUL),
        ),
        [
            (FIRST, 130.48),
            (date(2026, 5, 20), 116.49999999999999),
            (date(2026, 6, 1), 125.5),
        ],
        "59014d0145a41a62d94040d00f97cee1bfbc1569b843cbd1ac7e0674a8c2253d",
        basis=MeasurementBasis.AC_GENERATION,
    ),
    "days-of-23-and-25-hours": Case(
        (Row(1, FIRST, 40, 50.3, 7),),
        (
            loss(date(2026, 3, 29), date(2026, 3, 30), 7, zone=BERLIN),
            loss(date(2026, 10, 25), date(2026, 10, 26), 1, 2, zone=BERLIN),
        ),
        [
            (FIRST, 50.3),
            (date(2026, 3, 29), 43.11428571428571),
            (date(2026, 3, 30), 50.3),
            (date(2026, 10, 25), 35.92857142857143),
            (date(2026, 10, 26), 50.3),
        ],
        "f51be73fd34b126eb9628b6b027025db485ba499dd897874939914bdc4b9b8da",
        zone=BERLIN,
    ),
    "a-day-lost-in-part-stays-in-service": Case(
        (SITE,),
        (
            PartialOutage(
                hours_after_midnight(date(2026, 4, 1), 9),
                hours_after_midnight(date(2026, 4, 4), 15),
                frozenset({5}),
                None,
            ),
        ),
        [
            (FIRST, 130.48),
            (date(2026, 4, 2), 125.81999999999998),
            (date(2026, 4, 4), 130.48),
        ],
        "42e1e3ffcc6ba4a7c5d9522fb27284ae64f0afcbe2bba67e25079dd348fc4455",
    ),
}


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_whole_day_losses_keep_their_recorded_figures(case: Case) -> None:
    method = dated_facts_in_service(case.rows, case.losses, case.zone, case.basis)
    detection = capacity_in_service(case.rows, case.losses, case.zone)

    assert [(fact.first_day, fact.dc_mw) for fact in method] == case.dc_mw
    assert facts_digest(method) == case.digest
    assert [(day, covering(detection, day).dc_mw) for day, _ in case.dc_mw] == case.dc_mw
