import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import cache
from math import isfinite
from typing import TYPE_CHECKING, cast

from pyracast.openmeteo.access import ROADS, Mode, Road
from pyracast.openmeteo.client import (
    CENTRE_FILE_HOSTS,
    FIXED_PARAMS,
    FORECAST_PATH,
    HOSTS,
    Endpoint,
)
from pyracast.openmeteo.series import HOUR, VARIABLES, Model, Variable

from .plan import (
    FIXED_PURCHASE_KINDS,
    FIXED_THROUGH,
    LEAD_DAYS,
    NAMED_PURCHASE_CYCLES,
    SINGLE_RUNS_FROM,
    Kind,
)

if TYPE_CHECKING:
    from .models import HostedRun

CONTRACT_VERSION = 1
CONTRACT_META_KEYS = frozenset(
    {
        "contract_version",
        "processing_generation",
        "mode",
        "product",
        "model",
        "applicable_domains",
        "endpoint",
        "host",
        "path",
        "kind",
        "lead_days",
        "hour_count",
        "requested_variables",
        "stored_variables",
        "units",
        "time_semantics",
        "elevation_treatment",
    }
)
PROCESSING_GENERATION = "openmeteo_hourly_v1"
STORED_COLUMNS = {
    Variable.SHORTWAVE_RADIATION: "ghi",
    Variable.DIRECT_NORMAL_IRRADIANCE: "dni",
    Variable.DIFFUSE_RADIATION: "dhi",
    Variable.TEMPERATURE_2M: "temperature_2m",
    Variable.WIND_SPEED_10M: "wind_speed_10m",
}
VALUE_ARRAYS = tuple(STORED_COLUMNS.values())


def weather_hosts(mode: str, endpoint: str) -> frozenset[str]:
    """Every host that may have answered a request of the contract."""
    hosts = (HOSTS.get((road, Endpoint(endpoint))) for road in ROADS[Mode(mode)])
    centre = CENTRE_FILE_HOSTS if endpoint == Endpoint.SINGLE_RUNS else ()
    return frozenset(filter(None, (*hosts, *centre)))


def contract_digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _profile(mode: str, model: str, kind: str) -> dict[str, object]:
    lead = LEAD_DAYS.get(cast(Kind, kind))
    endpoint = Endpoint.SINGLE_RUNS if lead is None else Endpoint.PREVIOUS_RUNS
    suffix = "" if lead is None else f"_previous_day{lead}"
    return {
        "contract_version": CONTRACT_VERSION,
        "processing_generation": PROCESSING_GENERATION,
        "mode": mode,
        "product": "single_run" if lead is None else "previous_runs",
        "model": model,
        "applicable_domains": list(Model(model).domains),
        "endpoint": endpoint,
        "host": HOSTS[Road(mode), endpoint],
        "path": FORECAST_PATH,
        "kind": kind,
        "lead_days": lead,
        "hour_count": 72 if lead is None else 24,
        "requested_variables": [f"{v}{suffix}" for v in VARIABLES],
        "stored_variables": list(VALUE_ARRAYS),
        "units": {v.value: v.unit for v in VARIABLES},
        "time_semantics": {v.value: v.kind for v in VARIABLES},
        **dict(FIXED_PARAMS),
        "elevation_treatment": "provider_default_dem",
    }


@cache
def contract_sha256(mode: str, model: str, kind: str) -> str:
    return contract_digest(_profile(mode, model, kind))


def feed_contract_sha256(mode: Mode) -> str:
    return contract_digest(
        {
            "items": sorted(
                (model.value, kind, contract_sha256(mode, model, kind))
                for model in Model
                for kind in (*FIXED_PURCHASE_KINDS, "single_run")
            ),
            "cycles": NAMED_PURCHASE_CYCLES,
            "from": SINGLE_RUNS_FROM.isoformat(),
            "through": FIXED_THROUGH.isoformat(),
        }
    )


def finite_mask(values: Sequence[float | None]) -> str:
    bits = sum(1 << i for i, v in enumerate(values) if v is not None and isfinite(v))
    return f"{bits:0{len(values) // 4}x}"


def run_contract_fields(run: HostedRun) -> dict[str, str | None]:
    first = run.first_hour.astimezone(UTC)
    return {
        "latitude": f"{run.latitude:.2f}",
        "longitude": f"{run.longitude:.2f}",
        "run_time": run.run_time.astimezone(UTC).isoformat() if run.run_time else None,
        "first_hour": first.isoformat(),
        "end_hour": (first + run.hour_count * HOUR).isoformat(),
    }


def evidence_values(run: HostedRun, *, received_at: datetime | None) -> dict[str, object]:
    legacy = received_at is None
    contract = _profile(run.mode, run.model, run.kind)
    contract.update(run_contract_fields(run))
    if legacy:
        contract["recorded_request"] = run.request
    domains = Model(run.model).domains
    source = {
        "contract_sha256": contract_sha256(run.mode, run.model, run.kind),
        "contract": contract,
        "domain_evidence": {
            "configured_domains": list(domains),
            "hourly_attribution": "single_domain"
            if len(domains) == 1
            else "unattributed_multi_domain",
            "observed_runs": None,
        },
        "legacy": legacy,
    }
    provenance = contract_digest(
        {
            **source,
            "version": run.version,
            "numerical_sha256": run.sha256,
            "cell_latitude": float(run.cell_latitude).hex(),
            "cell_longitude": float(run.cell_longitude).hex(),
            "elevation_m": float(run.elevation_m).hex(),
            "fetched_at": run.fetched_at.astimezone(UTC).isoformat(),
            "received_at": received_at.astimezone(UTC).isoformat() if received_at else None,
        }
    )
    return {
        **source,
        "contract_version": CONTRACT_VERSION,
        "provenance_sha256": provenance,
        "received_at": received_at,
        **{f"{name}_mask": finite_mask(getattr(run, name)) for name in VALUE_ARRAYS},
    }
