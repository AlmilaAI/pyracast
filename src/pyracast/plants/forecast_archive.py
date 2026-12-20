import logging
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from django.db.models import F

from pyracast.background.failures import log_failure
from pyracast.forecast_method.contract import DatedFacts, Site
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import capacity_rows, in_force, latest_capacity
from pyracast.plants.forecasting import (
    calibration_at,
    forecast_daylight,
    forecast_payload,
    power_intervals,
)
from pyracast.plants.incident_forecasts import (
    incident_scenario,
    issue_power_intervals,
    quarter_archive_scenario,
    scenario_records,
    with_calibration_evidence,
)
from pyracast.plants.incident_policy import exclusions_changed
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.layout import dated_layouts, layout_refusal, method_cap_mw
from pyracast.plants.measurements import production_identity_at
from pyracast.plants.models import ForecastIssuance, Plant, PlantConfiguration
from pyracast.plants.quarter_forecast import quarter_payload
from pyracast.plants.transfer import transfer_model
from pyracast.solar import daylight_window

logger = logging.getLogger(__name__)

ARCHIVE_SELECTION_POLICY = "latest-published-pre-daylight-issuance-v1"


@dataclass(frozen=True)
class PreparedForecastIssuance:
    plant_id: int
    configuration_id: int
    snapshot_id: int
    binding_id: int
    collected_at: datetime
    issued_at: datetime | None
    target_date: date
    cutoff_at: datetime
    calibration_id: int | None
    model_version: str
    factor: float
    payloads: dict[str, dict[str, object]]
    outage_scenarios: dict[str, dict[str, object] | None]


class Located(Protocol):
    @property
    def timezone(self) -> str: ...

    @property
    def latitude(self) -> float: ...

    @property
    def longitude(self) -> float: ...


def forecast_cutoff(day: date, located: Located) -> datetime:
    daylight = daylight_window(day, located.timezone, located.latitude, located.longitude)
    start, _ = local_day_bounds(day, located.timezone)
    return daylight.windows[0][0] if daylight.windows else start


def prepare_forecast_issuances(snapshot: ForecastSnapshot) -> tuple[PreparedForecastIssuance, ...]:
    if snapshot.source_kind != "forecast" or (
        snapshot.issued_at is not None and snapshot.issued_at > snapshot.collected_at
    ):
        return ()
    configuration = (
        PlantConfiguration.objects.select_related("binding", "plant")
        .filter(
            plant__region_id=snapshot.binding.region_id,
            plant__current_configuration_id=F("pk"),
        )
        .first()
    )
    return _prepare_for_configuration(snapshot, configuration)


def _prepare_for_configuration(
    snapshot: ForecastSnapshot, configuration: PlantConfiguration | None
) -> tuple[PreparedForecastIssuance, ...]:
    if (
        configuration is None
        or configuration.binding_id != snapshot.binding_id
        or configuration.created_at > snapshot.collected_at
    ):
        return ()
    selected = snapshot_rows(snapshot)
    if any(
        row.get("source_kind", "forecast") != "forecast" or row.get("source_kinds")
        for row in selected
    ):
        return ()
    capacity_revision = latest_capacity(configuration.plant_id, as_of=snapshot.collected_at)
    if capacity_revision is None:
        return ()
    rows = capacity_rows(capacity_revision)
    calibration = calibration_at(configuration, snapshot.collected_at, rows=rows)
    if calibration is not None and not production_identity_at(calibration, snapshot.collected_at):
        calibration = None
    evidence_changed = calibration is not None and exclusions_changed(
        calibration, snapshot.collected_at
    )
    factor = float(calibration.factor) if calibration and calibration.factor is not None else 1.0
    model = transfer_model(configuration, calibration, rows)
    native = power_intervals(
        snapshot, configuration, model_version=model, rows=rows, source_intervals=selected
    )
    first = snapshot.collected_at.astimezone(ZoneInfo(configuration.timezone)).date()
    prepared = []
    for offset in range(3):
        day = first + timedelta(days=offset)
        # A zone change can put the collection day before the earliest row.
        capacity = in_force(rows, day)
        if capacity is None:
            continue
        start, end = local_day_bounds(day, configuration.timezone)
        if not any(row.start < end and row.end > start for row in native):
            continue
        cutoff = forecast_cutoff(day, configuration)
        if snapshot.collected_at >= cutoff or (
            snapshot.issued_at is not None and snapshot.issued_at >= cutoff
        ):
            continue
        hourly = with_calibration_evidence(
            forecast_payload(
                configuration,
                snapshot,
                calibration,
                day,
                DEFAULT_FORECAST_INTERVAL_MINUTES,
                model_version=model,
                rows=rows,
            ),
            evidence_changed,
        )
        incidents = scenario_records(configuration.plant_id, start, end, snapshot.collected_at)
        hourly_scenario = incident_scenario(
            {
                "plant_id": configuration.plant_id,
                "configuration_id": configuration.pk,
                "calibration_id": calibration.pk if calibration else None,
                "result": hourly,
            },
            day,
            DEFAULT_FORECAST_INTERVAL_MINUTES,
            snapshot.collected_at,
            evidence_changed=evidence_changed,
            configuration=configuration,
            incidents=incidents,
        ).scenario
        payloads: dict[str, dict[str, object]] = {"60": hourly}
        scenarios: dict[str, dict[str, object] | None] = {"60": hourly_scenario}
        if layout_refusal((capacity,), configuration.measurement_basis) is None:
            try:
                limit = method_cap_mw(capacity, configuration.measurement_basis)
                site = Site(float(configuration.latitude), float(configuration.longitude), 0.0)
                facts = DatedFacts(capacity.first_day, capacity.dc_capacity_mw, limit)
                (layout,) = dated_layouts((capacity,))
                daylight, energy_windows = forecast_daylight(configuration, day, selected)
                quarter_result = with_calibration_evidence(
                    quarter_payload(
                        hourly,
                        site=site,
                        facts=facts,
                        layout=layout,
                        start=start,
                        end=end,
                        daylight=daylight,
                        energy_windows=energy_windows,
                        limit_mw=limit,
                        factor=factor,
                        provenance_extra={"quarter_shape_altitude_m": 0.0},
                    ),
                    evidence_changed,
                )
                quarter_steps = issue_power_intervals(quarter_result, 15, allow_incomplete=True)
                quarter_scenario = quarter_archive_scenario(
                    quarter_result,
                    configuration,
                    capacity,
                    quarter_steps,
                    incidents,
                    (start, end),
                    daylight,
                    energy_windows,
                    snapshot.collected_at,
                    evidence_changed=evidence_changed,
                    hourly_scenario=hourly_scenario,
                )
            except Exception as error:
                log_failure(
                    logger,
                    "archive_quarter_payload_failed",
                    error,
                    plant_id=configuration.plant_id,
                    day=day,
                )
            else:
                payloads["15"] = quarter_result
                scenarios["15"] = quarter_scenario
        prepared.append(
            PreparedForecastIssuance(
                plant_id=configuration.plant_id,
                configuration_id=configuration.pk,
                snapshot_id=snapshot.pk,
                binding_id=snapshot.binding_id,
                collected_at=snapshot.collected_at,
                issued_at=snapshot.issued_at,
                target_date=day,
                cutoff_at=cutoff,
                calibration_id=calibration.pk if calibration else None,
                model_version=cast(str, payloads["60"]["model_version"]),
                factor=factor,
                payloads=payloads,
                outage_scenarios=scenarios,
            )
        )
    return tuple(prepared)


def save_forecast_issuances(
    prepared: tuple[PreparedForecastIssuance, ...],
    snapshot: ForecastSnapshot,
    published_at: datetime,
    *,
    plant: Plant | None,
) -> None:
    """The publisher owns the transaction and region/job/plant/account locks."""
    if published_at.utcoffset() is None:
        raise ValueError("Publication time must be timezone-aware.")
    for item in prepared:
        if (
            plant is None
            or plant.pk != item.plant_id
            or plant.current_configuration_id != item.configuration_id
        ):
            continue
        if (
            snapshot.pk != item.snapshot_id
            or snapshot.binding_id != item.binding_id
            or snapshot.source_kind != "forecast"
            or snapshot.collected_at != item.collected_at
            or snapshot.issued_at != item.issued_at
        ):
            raise ValueError("Prepared issuance and acquisition must match.")
        if not item.collected_at <= published_at < item.cutoff_at or (
            item.issued_at is not None and item.issued_at > item.collected_at
        ):
            continue
        payloads = deepcopy(item.payloads)
        scenarios = deepcopy(item.outage_scenarios)
        outputs = list(payloads.values())
        for scenario in scenarios.values():
            if scenario is None:
                continue
            outputs.append(cast(dict[str, object], scenario["result"]))
            for incident in cast(list[dict[str, object]], scenario["incidents"]):
                for field in ("recorded_at", "starts_at", "ends_at", "cancelled_at"):
                    stamp = cast(datetime | None, incident[field])
                    incident[field] = stamp.isoformat() if stamp is not None else None
        for payload in outputs:
            provenance = cast(dict[str, object], payload["provenance"])
            provenance.update(
                selection_policy=ARCHIVE_SELECTION_POLICY,
                collected_at=item.collected_at.isoformat(),
                published_at=published_at.isoformat(),
                selection_cutoff=item.cutoff_at.isoformat(),
                calibration_id=item.calibration_id,
                model_version=item.model_version,
                factor=item.factor,
            )
        ForecastIssuance.objects.get_or_create(
            plant_id=item.plant_id,
            snapshot=snapshot,
            target_date=item.target_date,
            defaults={
                "configuration_id": item.configuration_id,
                "calibration_id": item.calibration_id,
                "published_at": published_at,
                "cutoff_at": item.cutoff_at,
                "model_version": item.model_version,
                "factor": item.factor,
                "payloads": payloads,
                "outage_scenarios": scenarios,
            },
        )
