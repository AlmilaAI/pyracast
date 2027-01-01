"""A plant under invented clouds, whose sky stays inside what the versions learnt."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from types import MappingProxyType
from unittest.mock import patch

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.forecast_method.contract import Site
from pyracast.method_forecasts import calculation
from pyracast.method_forecasts import forecast_update_runtime as updates
from pyracast.method_forecasts.forecast_update_scope import DueCall
from pyracast.method_forecasts.inputs import prepared_together
from pyracast.plants.models import MethodIssue, Plant, PlantCapacity
from pyracast.shared_correction import centre_version
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
from tests.support import morning_history
from tests.support.centre_weather import cloud_of, keep_history, weather_hour
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    make_tracker_site,
    seed_meter_days,
    seed_weather_history,
    solar_transport,
)

SITE = Site(39.0, 35.0, 1000.0)
CENTRE_DAYS = 40


def share_of_light(hour: datetime) -> float:
    return 0.6 * cloud_of(hour.date())


def clouded_environment(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    """Install socket guard, mock weather transport, frozen clock and curve for a clouded plant."""
    solar_transport(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    monkeypatch.setattr(
        morning_history,
        "_solar_point",
        lambda at, model, lat, lon: weather_hour(
            Site(lat, lon, SITE.altitude_m), at, morning_history.MODEL_FACTORS[model]
        ),
    )


def clouded_plant(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    record_days: int,
    *,
    last_read: date = TODAY - DAY,
) -> tuple[User, Plant]:
    """With readings from so many days ago and the weather centres' runs until today."""
    clouded_environment(monkeypatch, settings)
    first = TODAY - record_days * DAY
    member, _, _, _, plant = make_tracker_site(label="tomorrow", first_day=first)
    seed_weather_history(39.0, 35.0, first, TODAY - DAY)
    seed_meter_days(plant, member, first, last_read, share=share_of_light)
    keep_history(SITE, TODAY - min(record_days, CENTRE_DAYS) * DAY, TODAY)
    return member, plant


def updated(
    rows: list[MethodIssue], capacity: PlantCapacity, incident_revision_ids: tuple[int, ...] = ()
) -> dict[int, updates._Recalculated]:
    """The issues of the days ahead, computed again with another capacity or with outages."""
    due = DueCall(
        call_key=(rows[0].plant_id, REFERENCE, REFERENCE),  # type: ignore[arg-type]
        lane="",
        priority_band=0,
        focus_date=TOMORROW,
        directly_covered=True,
        automatic_candidate=True,
        target_call_fingerprint="",
        reason="",
        target_days=(TOMORROW, AFTER),
        issue_ids=tuple(row.pk for row in rows),
        day_fingerprints=MappingProxyType({}),
        incident_revision_ids=incident_revision_ids,
        capacity=capacity,
    )
    again: dict[int, updates._Recalculated] = {}
    for group in prepared_together(rows):
        again |= updates._recalculate(
            group, due, "Europe/Istanbul", known_at=REFERENCE + HOUR, started=0.0
        )
    return again


@contextmanager
def by_the_release_before() -> Iterator[None]:
    """Which gave a plant with fewer panels over its cap than the fits learnt the base alone."""
    former = {name: replace(held, least_dcac=None) for name, held in CENTRE_VERSIONS.items()}
    with (
        patch.object(centre_version, "CENTRE_VERSIONS", former),
        patch.object(calculation, "CENTRE_VERSIONS", former),
    ):
        yield
