from types import MappingProxyType

from pyracast.forecast_method import candidates
from pyracast.forecast_method.contract import DayForecast, MethodOutput
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import capacity_timeline
from pyracast.incidents.evidence import pinned_incidents
from pyracast.plants.capacity import capacity_rows
from pyracast.shared_correction.base_record import InverterAcInService
from pyracast.shared_correction.version import (
    OPEN_BLEND_V5,
    OPEN_BLEND_V5_SHARED,
    NewBaseDiagnostics,
    open_blend_v5,
    open_blend_v5_shared,
)

from .inputs import Prepared, WeatherSite, pinned_ids

# These lower the cap in a recorded partial outage; the others take the method input alone.
_NEW_BASE = MappingProxyType(
    {OPEN_BLEND_V5: open_blend_v5, OPEN_BLEND_V5_SHARED: open_blend_v5_shared}
)


def replayable_versions() -> frozenset[str]:
    others = candidates.replayable_versions().keys()
    if twice := sorted(others & _NEW_BASE.keys()):
        raise ValueError(f"A version is listed twice: {', '.join(twice)}")
    return frozenset(others | _NEW_BASE.keys())


def _inverter_ac_in_service(
    prepared: Prepared, site: WeatherSite
) -> tuple[InverterAcInService, ...]:
    """From the capacity and outage revisions the preparation read."""
    outages = pinned_incidents(
        site.facts.plant_id, pinned_ids(prepared.manifest["incident_revision_ids"])
    )
    timeline = capacity_timeline(
        capacity_rows(site.capacity), partial_outages(outages), site.plant.timezone
    )
    return tuple(
        InverterAcInService(period.starts_at, period.capacity.inverter_ac_mw)
        for period in timeline.periods
    )


def replay_forecast(version: str, prepared: Prepared, site: WeatherSite) -> MethodOutput:
    if version in _NEW_BASE:
        return _NEW_BASE[version](prepared.inputs, _inverter_ac_in_service(prepared, site))
    return candidates.replay_forecast(version, prepared.inputs)


def uncorrected_hours(day: DayForecast) -> int | None:
    """Daylight hours a corrected day left as they were; None on a day without a correction."""
    known = day.diagnostics
    if isinstance(known, NewBaseDiagnostics) and known.model is not None:
        return known.uncorrected_hours
    return None


# A name in both lists is refused when the module loads, before any replay.
replayable_versions()
