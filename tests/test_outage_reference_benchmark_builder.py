import json
import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command

from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.management.commands.build_outage_reference_benchmark import (
    build_report,
)
from pyracast.method_forecasts.management.commands.select_outage_reference import _read_benchmark

FIRST = datetime(2026, 10, 4, tzinfo=UTC)
HOUR = timedelta(hours=1)
NOW = FIRST + timedelta(days=30)


def hourly_input() -> dict[str, Any]:
    scope = {"plant_id": 7, "configuration_id": 9, "meter_identity_id": None}
    document: dict[str, Any] = {
        "benchmark_id": "paired-test",
        "fit_through": FIRST.isoformat(),
        "holdout_start": FIRST.isoformat(),
        "holdout_end": (FIRST + timedelta(days=15)).isoformat(),
    }
    for name, value in (("measured", 10), ("solcast", 12), ("satellite", 7)):
        hours = []
        for week in range(3):
            for hour in range(24):
                start = FIRST + timedelta(weeks=week, hours=hour)
                if name == "satellite":
                    start = start.astimezone(timezone(3 * HOUR))
                row = {"start": start.isoformat(), "end": (start + HOUR).isoformat(), "mwh": value}
                if name == "measured":
                    row["eligible"] = True
                hours.append(row)
        document[name] = {"scope": dict(scope), "hours": hours}
    document["solcast"]["reference_model"] = "reference-power-transfer-v1"
    document["satellite"]["reference_model"] = "dwd_sis_europe_africa_v4/horizontal-irradiance-v1"
    return document


def test_stdin_builds_a_deterministic_aggregate_accepted_by_the_recorder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = hourly_input()
    document["measured"]["hours"][0]["mwh"] = None
    document["solcast"]["hours"].pop(1)
    document["satellite"]["hours"][2]["mwh"] = None
    document["measured"]["hours"][3]["eligible"] = False
    for name in ("measured", "satellite", "solcast"):
        document[name]["hours"][-1]["mwh"] = 0
    output = StringIO()
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(document)))
    monkeypatch.setattr("django.utils.timezone.now", lambda: NOW)
    call_command("build_outage_reference_benchmark", stdout=output)
    aggregate = tmp_path / "aggregate.json"
    aggregate.write_text(output.getvalue(), encoding="utf-8")
    benchmark = _read_benchmark(aggregate)
    winner, proof = benchmark.selection(NOW)
    assert winner == "solcast_estimated_actuals"
    assert proof["paired_hours"] == 68
    assert proof["actual_mwh"] == 670
    assert [(week.starts_on.isoformat(), week.hours) for week in benchmark.weeks] == [
        ("2026-09-28", 20),
        ("2026-10-05", 24),
        ("2026-10-12", 24),
    ]
    assert benchmark.weeks[0].solcast_absolute == benchmark.weeks[0].solcast_signed == 40
    assert benchmark.weeks[0].satellite_absolute == 60
    assert benchmark.weeks[0].satellite_signed == -60
    for name in ("measured", "satellite", "solcast"):
        document[name]["hours"].reverse()
    assert json.loads(output.getvalue()) == build_report(document, NOW)


def test_the_report_names_the_reference_series_it_compared_inside_its_digest() -> None:
    report = build_report(hourly_input(), NOW)

    assert report["reference_models"] == {
        "solcast_estimated_actuals": "reference-power-transfer-v1",
        "dwd_mtg_open_meteo": "dwd_sis_europe_africa_v4/horizontal-irradiance-v1",
    }
    digest = report.pop("evidence_sha256")
    assert sha256(canonical_json(report).encode("utf-8")).hexdigest() == digest


@pytest.mark.parametrize("source", ["solcast", "satellite"])
@pytest.mark.parametrize("model", [None, "", 7, "m" * 101])
def test_each_reference_series_must_name_its_reference_model(source: str, model: object) -> None:
    document = hourly_input()
    if model is None:
        del document[source]["reference_model"]
    else:
        document[source]["reference_model"] = model

    with pytest.raises(ValueError, match="names its reference model"):
        build_report(document, NOW)


@pytest.mark.parametrize("models", [["satellite"], {"dwd_mtg_open_meteo": 7}])
def test_a_report_whose_reference_models_are_not_named_text_cannot_be_read(
    tmp_path: Path, models: object
) -> None:
    report = {**build_report(hourly_input(), NOW), "reference_models": models}
    del report["evidence_sha256"]
    report["evidence_sha256"] = sha256(canonical_json(report).encode("utf-8")).hexdigest()
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")

    with pytest.raises(TypeError, match="map each source"):
        _read_benchmark(path)


def test_disjoint_reference_hours_cannot_count_as_paired_coverage() -> None:
    document = hourly_input()
    document["holdout_end"] = (FIRST + timedelta(days=16)).isoformat()
    for row in document["satellite"]["hours"]:
        for key in ("start", "end"):
            row[key] = (datetime.fromisoformat(row[key]) + timedelta(days=1)).isoformat()
        document["measured"]["hours"].append({**row, "mwh": 10, "eligible": True})
    with pytest.raises(ValidationError, match="insufficient measured coverage"):
        build_report(document, NOW)


def test_hourly_absolute_errors_do_not_cancel_within_the_week() -> None:
    document = hourly_input()
    for index, row in enumerate(document["solcast"]["hours"]):
        row["mwh"] = 8 if index % 2 == 0 else 12
    for row in document["satellite"]["hours"]:
        row["mwh"] = 11
    result = build_report(document, NOW)
    weekly = result["weekly"]
    assert isinstance(weekly, list)
    assert weekly[0]["solcast_absolute"] == 48
    assert weekly[0]["solcast_signed"] == 0
    assert weekly[0]["satellite_absolute"] == weekly[0]["satellite_signed"] == 24


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("start", FIRST.replace(tzinfo=None).isoformat(), "offset"),
        ("end", (FIRST + HOUR / 2).isoformat(), "complete UTC hour"),
        ("start", (FIRST - HOUR).isoformat(), "inside the holdout"),
        ("mwh", -1, "nonnegative"),
        ("mwh", True, "nonnegative"),
        ("eligible", 1, "boolean eligibility"),
    ],
)
def test_invalid_intervals_and_energies_are_rejected(
    field: str, value: object, message: str
) -> None:
    document = hourly_input()
    document["measured"]["hours"][0][field] = value
    with pytest.raises(ValueError, match=message):
        build_report(document, NOW)


def test_ambiguous_hours_scope_and_fit_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    document = hourly_input()
    duplicate = deepcopy(document["satellite"]["hours"][0])
    duplicate.update(start=FIRST.isoformat(), end=(FIRST + HOUR).isoformat())
    document["satellite"]["hours"].append(duplicate)
    with pytest.raises(ValueError, match="duplicate UTC hour"):
        build_report(document, NOW)
    document["satellite"]["hours"].pop()
    document["satellite"]["scope"]["meter_identity_id"] = 19
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(document)))
    with pytest.raises(CommandError, match="same measurement scope"):
        call_command("build_outage_reference_benchmark")
    document["satellite"]["scope"]["meter_identity_id"] = None
    document["fit_through"] = (FIRST + HOUR).isoformat()
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(document)))
    with pytest.raises(CommandError, match="completed holdout"):
        call_command("build_outage_reference_benchmark")


@pytest.mark.parametrize(
    ("scope", "message"),
    [
        ({"plant_id": 7, "configuration_id": 9}, "plant, configuration and meter"),
        ({"plant_id": 7, "configuration_id": 9, "meter_identity_id": False}, "positive integers"),
    ],
)
def test_malformed_scope_is_rejected(scope: dict[str, object], message: str) -> None:
    document = hourly_input()
    document["solcast"]["scope"] = scope
    with pytest.raises(ValueError, match=message):
        build_report(document, NOW)


@pytest.mark.parametrize(
    ("hours", "weeks", "energy_mwh", "suffices"),
    [(48, 3, 0.1, True), (47, 3, 1.0, False), (48, 2, 1.0, False), (48, 3, 0.0, False)],
)
def test_the_coverage_rule_needs_48_hours_in_three_weeks_with_measured_energy(
    hours: int, weeks: int, energy_mwh: float, suffices: bool
) -> None:
    from pyracast.method_forecasts.outage_reference_benchmark import coverage_suffices

    assert coverage_suffices(hours, weeks, energy_mwh) is suffices


def test_an_hour_belongs_to_the_iso_week_of_its_utc_start() -> None:
    from datetime import date

    from pyracast.method_forecasts.outage_reference_benchmark import iso_week_start

    sunday_night = datetime(2026, 10, 11, 23, tzinfo=UTC)
    istanbul_monday = sunday_night.astimezone(timezone(timedelta(hours=3)))

    assert iso_week_start(sunday_night) == date(2026, 10, 5)
    assert iso_week_start(istanbul_monday) == date(2026, 10, 5)
    assert iso_week_start(sunday_night + timedelta(hours=1)) == date(2026, 10, 12)
