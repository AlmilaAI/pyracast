from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.db.models import Max
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.incidents.candidates import (
    ConfirmCandidate,
    LinkCandidate,
    RejectCandidate,
    review_candidate,
    take_back_refusal,
)
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateKind,
    PlantIncident,
    StopDecision,
)
from pyracast.local_time import local_day_bounds
from pyracast.metering.market_price_models import MarketPrice
from pyracast.method_forecasts import stop_judgement_runtime, stop_light
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.weather_requests import fetch_outage_light
from pyracast.openmeteo.satellite import GHI_VARIABLE
from pyracast.plants.capacity import Correct, Row, Values, capacity_rows, current_capacity
from pyracast.plants.models import LicenceKind, Plant, RegimeOrigin, SchemeKind, SellerKind
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import RegimeRow, latest_regime, record_regime, regime_rows
from tests.support.domain import System, make_system
from tests.support.outage_records import record_outage
from tests.support.production_changes import edit, write
from tests.support.satellite import satellite_provider

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
ISTANBUL = "Europe/Istanbul"
ANATOLIA = (40.0, 29.0)
# A clear November day at the plant: local hours in which every satellite sees a bright sky.
LIT = range(8, 17)
PRODUCING_MW = 30.0

RUNNING = RejectCandidate("")

# Receives the satellite product and the start of an hour.
type Sky = Callable[[str, datetime], float | None]


class StandingPlant:
    """An approved plant with stored readings, under a sky and a clock that the test sets."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        settings: Any,
        zone: str = ISTANBUL,
        place: tuple[float, float] = ANATOLIA,
    ) -> None:
        self._monkeypatch = monkeypatch
        settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
        self.zone = zone
        self.place = place
        self.requests: list[httpx.Request] = []
        monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
        self.clock(self.at(date(2026, 10, 1), 12))
        self.sky(self.clear_sky)
        self.system = make_system(approved=True)
        self.plant = self.new_plant(self.system)

    def new_plant(self, system: System) -> Plant:
        region = system.region
        region.timezone = self.zone
        region.latitude, region.longitude = self.place
        region.save(update_fields=["timezone", "latitude", "longitude"])
        return create_plant(
            Member(system.member),
            system.tenant.pk,
            region.pk,
            PlantParameters(production_start=date(2026, 3, 1), name="Plant"),
            Values(100, 130),
        )

    def clear_sky(self, _model: str, start: datetime) -> float | None:
        return 400.0 if start.astimezone(ZoneInfo(self.zone)).hour in LIT else 0.0

    def sky(self, sky: Sky) -> None:
        self._monkeypatch.setattr(
            stop_light,
            "fetch_light",
            partial(
                fetch_outage_light,
                transport=satellite_provider(
                    lambda variable, stamp: sky(
                        variable.removeprefix(f"{GHI_VARIABLE}_"), stamp - HOUR
                    ),
                    self.requests,
                ),
            ),
        )

    def clock(self, moment: datetime) -> None:
        self._monkeypatch.setattr(timezone, "now", lambda: moment.astimezone(UTC))

    def at(self, day: date, hour: int, minute: int = 0) -> datetime:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(self.zone))

    def measure(
        self,
        day: date,
        standing: Iterable[int] = (),
        *,
        missing: Iterable[int] = (),
        impossible: Iterable[int] = (),
        minutes: int = 60,
        plant: Plant | None = None,
        system: System | None = None,
    ) -> None:
        """Store the day's readings, at zero in the `standing` hours; earlier ones are corrected.
        The `impossible` hours keep their reading, marked invalid."""
        plant = plant or self.plant
        midnight, end = local_day_bounds(day, self.zone)
        idle, silent, faulty = set(standing), set(missing), set(impossible)
        step = timedelta(minutes=minutes)
        heads = dict(
            plant.productionobservation_set.filter(starts_at__gte=midnight, starts_at__lt=end)
            .values("starts_at")
            .annotate(newest=Max("pk"))
            .values_list("starts_at", "newest")
        )
        changes = []
        for index in range((end - midnight) // step):
            start = midnight + index * step
            hour = start.astimezone(ZoneInfo(self.zone)).hour
            if hour in silent:
                continue
            power = PRODUCING_MW if hour in LIT and hour not in idle else 0.0
            changes.append(
                edit(
                    start,
                    power * minutes / 60,
                    minutes=minutes,
                    revision_id=heads.get(start),
                    quality="invalid" if hour in faulty else "valid",
                )
            )
        write(system or self.system, plant, changes)

    def judge(self) -> None:
        stop_judgement_runtime.deliver_stop_judgement(self.plant.pk)

    def judge_late(self) -> None:
        stop_judgement_runtime.deliver_late_stops(self.plant.pk)

    def record(
        self, starts_at: datetime, ends_at: datetime | None, effect: str = "plant_stopped"
    ) -> PlantIncident:
        return record_outage(self.system, self.plant, starts_at, ends_at, effect)

    def review(
        self,
        card: OutageCandidate,
        decision: ConfirmCandidate | LinkCandidate | RejectCandidate,
    ) -> OutageCandidate:
        card.refresh_from_db()
        return review_candidate(
            Member(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            candidate_id=card.pk,
            expected_revision=card.revision,
            decision=decision,
        )

    def take_back(self, card: OutageCandidate) -> OutageCandidate:
        card.refresh_from_db()
        return take_back_refusal(
            Member(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            candidate_id=card.pk,
            expected_revision=card.revision,
        )

    def installed(self) -> Row:
        return capacity_rows(current_capacity(self.plant.pk))[0]

    def correct_capacity(self, row: Row) -> None:
        save_capacity(
            Member(self.system.member),
            self.system.tenant.pk,
            self.system.region.pk,
            self.plant.pk,
            current_capacity(self.plant.pk).revision,
            Correct(row),
        )

    def pay(
        self,
        scheme: SchemeKind | None,
        *,
        since: date = date(2026, 3, 1),
        until: date | None = None,
        licence: LicenceKind = LicenceKind.LICENSED,
    ) -> None:
        """Record how the plant is paid from a day on, beside what was recorded before."""
        latest = latest_regime(self.plant.pk)
        earlier = regime_rows(latest) if latest else ()
        licensed = licence == LicenceKind.LICENSED
        row = RegimeRow(
            entry=len(earlier) + 1,
            first_day=since,
            licence_kind=licence,
            seller=SellerKind.SELF if licensed else SellerKind.INCUMBENT_SUPPLIER,
            scheme=scheme,
            scheme_ends_on=until,
        )
        record_regime(
            self.plant,
            (*earlier, row),
            actor=self.system.member,
            origin=RegimeOrigin.WORKSPACE,
            revision=latest.revision + 1 if latest else 1,
            recorded_at=timezone.now(),
        )

    def prices(self, day: date, zero: Iterable[int], *, other: int = 2000) -> None:
        free = set(zero)
        MarketPrice.objects.bulk_create(
            MarketPrice(
                series="day_ahead",
                starts_at=self.at(day, hour),
                publication=1,
                price=0 if hour in free else other,
                first_seen_at=self.at(day - DAY, 14),
            )
            for hour in range(24)
        )

    def questions(self) -> list[OutageCandidate]:
        return list(
            OutageCandidate.objects.filter(
                plant=self.plant, kind=OutageCandidateKind.FULL_STOP, retired_at__isnull=True
            ).order_by("starts_at")
        )

    def verdicts(self) -> list[str]:
        return list(
            StopDecision.objects.filter(plant=self.plant, withdrawn_at__isnull=True)
            .order_by("starts_at")
            .values_list("verdict", flat=True)
        )

    def marks(self) -> tuple[datetime | None, datetime | None]:
        self.plant.refresh_from_db()
        return self.plant.stops_unjudged_since, self.plant.stop_judgement_due_at


def asked_stop(plant: Plant, starts_at: datetime, ends_at: datetime) -> OutageCandidate:
    """An open question about a judged stop that no reading has ended yet."""
    now = timezone.now()
    Plant.objects.filter(pk=plant.pk).update(stop_evidence_changed_since=None)
    card = OutageCandidate.objects.create(
        plant=plant,
        kind=OutageCandidateKind.FULL_STOP,
        status="ongoing",
        priority="red",
        starts_at=starts_at,
        observed_through=ends_at,
        actual_mwh=0,
        expected_mwh=30,
        severity=1,
        evidence={},
        evidence_start=starts_at,
        evidence_end=ends_at,
        evaluated_at=now,
        algorithm_version="stops-1",
        tracked_from=starts_at,
        tracked_through=ends_at,
    )
    StopDecision.objects.create(
        plant=plant,
        starts_at=starts_at,
        ends_at=ends_at,
        still_standing=True,
        verdict="asked",
        evidence={"proven": [starts_at.isoformat()]},
        engine_version="stops-1",
        candidate=card,
        decided_at=now,
    )
    return card
