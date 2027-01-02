import json
import tracemalloc
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.forecast_method.contract import DualAxisMount, Member
from pyracast.hosted_weather.models import HostedRun
from pyracast.incidents.models import IncidentRevision
from pyracast.metering.models import EpiasConnection, EpiasSnapshot
from pyracast.method_forecasts import replay_reads
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.regions.models import Region
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
from tests.support.forecast_replay import (
    AFTER_SLOT,
    CANDIDATE,
    DAY,
    FIRST,
    HOUR,
    MISSED,
    READ_AT,
    SECOND,
    ReplayPlant,
    call_for,
    day_of,
    fixed_history,
    history_hours,
    issued_late,
    local_hour,
    replay_plant,
    rewrite,
    without,
)
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import (
    FACTS,
    HISTORY_FROM,
    LIVE_SLOT,
    VERSION,
    accept_any_record,
    issue_only_by,
)
from tests.support.morning import hold_run

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import DayForecast
    from pyracast.method_forecasts.as_issued_scores import DayEvidence

pytestmark = pytest.mark.django_db(transaction=True)

VARIANTS = (
    "settlement_all_hours",
    "settlement_without_outages",
    "provisional_all_hours",
    "provisional_without_outages",
)
WHOLE = "settlement_all_hours"
RECORDS_AT = READ_AT - timedelta(hours=2)
LATE_RECORD = datetime(2026, 12, 1, 12, tzinfo=UTC)
HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))


@pytest.fixture
def replay(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> ReplayPlant:
    return replay_plant(monkeypatch, settings)


def recorded_morning(replay: ReplayPlant, **candidate: Any) -> None:
    replay.register(**candidate)
    for day in HISTORY_DAYS:
        replay.meters(day, kind="realtime_generation", value="20")
    replay.morning()
    for day in (FIRST, SECOND):
        replay.meters(day)
        replay.meters(day, kind="realtime_generation", value="20")
    replay.at(READ_AT)


def recorded_score(replay: ReplayPlant, day: date) -> dict[str, Any]:
    from dataclasses import asdict

    from pyracast.method_forecasts.as_issued_reads import (
        counted_figure,
        counted_issue,
        day_evidence,
        span_truth,
    )
    from pyracast.method_forecasts.as_issued_scores import score_day
    from pyracast.method_forecasts.assemble import canonical_json
    from pyracast.operator_commands import active_plant

    issue = replay.issue_on(day)
    truth = span_truth(active_plant(replay.plant.pk), day, day, READ_AT)
    evidence = day_evidence(truth, day, counted_issue(issue), counted_figure(issue, context="test"))
    return dict(json.loads(canonical_json(asdict(score_day(evidence)))))


def mismatched(replay: ReplayPlant, first: date, last: date, *options: str) -> dict[str, Any]:
    text, error = replay.replay(first, last, *options, "--json")
    assert error is not None
    assert error.returncode == 1
    assert str(error) == "Recorded issues did not replay to equal inputs and output."
    return dict(json.loads(text))


def assert_one_tracker_layout(replay: ReplayPlant) -> None:
    from pyracast.forecast_method.contract import DatedLayout
    from pyracast.forecast_method.method import DEFAULT_TRACKER

    calls = (*replay.issued_calls, *replay.candidate_calls)
    assert calls
    assert {inputs.plant.layouts_by_date for inputs in calls} == {
        (DatedLayout(HISTORY_FROM, (DEFAULT_TRACKER,)),)
    }


def unpaired(day: dict[str, Any]) -> bool:
    return all(day["pairs"][key] is None for key in VARIANTS)


def test_a_recorded_issue_replays_to_equal_inputs_and_output_scored_as_issued(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)

    document = replay.replay_json(FIRST, SECOND, "--candidate", CANDIDATE)

    assert document["replay_check"] == {"recorded": 2, "equal": 2, "mismatches": []}
    assert_one_tracker_layout(replay)
    for day in document["days"]:
        target = date.fromisoformat(day["day"])
        issue = replay.issue_on(target)
        scored = recorded_score(replay, target)
        assert day["a"]["score"] == scored
        assert set(day["a"]["score"]["variants"]) == set(VARIANTS)
        assert day["inputs"]["kind"] == "recorded"
        assert day["inputs"]["reason"] is None
        assert day["inputs"]["issue_id"] == issue.pk == scored["issue"]["id"]
        assert day["inputs"]["slot_at"] == LIVE_SLOT.isoformat()
        assert day["inputs"]["outages"] == "pinned"
        assert day["inputs"]["target_runs"] == issue.inputs["target_runs"]
        assert day["a"]["status"] == day["b"]["status"] == "issued"
        assert day["a"]["capacity_revision"] == issue.capacity.revision
        assert not unpaired(day)
    assert document["arms"] == {
        "a": {"version": VERSION, "records_known_at": None},
        "b": {"version": CANDIDATE, "records_known_at": None},
    }


def test_a_recorded_issue_of_the_earlier_manifest_shape_replays_equal(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)
    for day in (FIRST, SECOND):
        issue = replay.issue_on(day)
        rewrite(issue, inputs=without(issue.inputs, "meter_policy", "target_days"))

    document = replay.replay_json(FIRST, SECOND, "--candidate", CANDIDATE)

    assert document["replay_check"] == {"recorded": 2, "equal": 2, "mismatches": []}
    assert_one_tracker_layout(replay)


def test_a_changed_issued_version_is_a_loud_output_mismatch_and_the_day_is_unpaired(
    replay: ReplayPlant,
) -> None:
    from tests.support.forecast_replay import hourly_method

    recorded_morning(replay)
    replay.issue_with(hourly_method(VERSION, replay.issued_calls, share=0.9))
    issue = replay.issue_on(FIRST)

    text, error = replay.replay(FIRST, FIRST, "--candidate", CANDIDATE)
    document = mismatched(replay, FIRST, FIRST, "--candidate", CANDIDATE)

    assert error is not None
    assert error.returncode == 1
    lines = text.splitlines()
    assert lines[0] == f"Method replay · plant {replay.plant.pk}"
    assert lines[1].startswith("MISMATCH: 1 of 1")
    assert str(issue.pk) in lines[2]
    assert "output" in lines[2]
    assert "Replay check: 1 recorded, 0 equal" in text
    assert document["replay_check"] == {
        "recorded": 1,
        "equal": 0,
        "mismatches": [
            {
                "issue_id": issue.pk,
                "day": FIRST.isoformat(),
                "inputs_equal": True,
                "output_equal": False,
                "error": None,
            }
        ],
    }
    (day,) = document["days"]
    assert unpaired(day)
    assert day["a"]["score"] == recorded_score(replay, FIRST)
    assert document["hourly"]["days"] == [{"day": FIRST.isoformat(), "variants": None}]
    recorded = document["hourly"]["summary"]["recorded"]
    assert recorded["unpaired_days"] == [FIRST.isoformat()]
    assert all(recorded["variants"][key]["paired_hours"] == 0 for key in VARIANTS)


def test_a_changed_meter_policy_is_an_input_mismatch(replay: ReplayPlant) -> None:
    replay.register()
    pair_start = datetime(2026, 11, 27, 10, tzinfo=UTC)
    replay.at(LIVE_SLOT - timedelta(hours=2))
    for offset, energy in ((0, 0.0), (30, 1.25)):
        ProductionObservation.objects.create(
            plant=replay.plant,
            configuration=replay.configuration,
            measurement_basis=replay.configuration.measurement_basis,
            starts_at=pair_start + timedelta(minutes=offset),
            ends_at=pair_start + timedelta(minutes=offset + 30),
            energy_mwh=energy,
            quality="valid",
            source="Meter file",
            recorded_by_id=replay.configuration.created_by_id,
        )
    replay.morning()
    issue = replay.issue_on(FIRST)
    assert issue.inputs["meter_policy"] == "complete_utc_hours_v3"
    rewrite(issue, inputs=without(issue.inputs, "meter_policy"))
    replay.at(READ_AT)

    document = mismatched(replay, FIRST, FIRST, "--candidate", CANDIDATE)

    (mismatch,) = document["replay_check"]["mismatches"]
    assert mismatch["inputs_equal"] is False
    assert mismatch["output_equal"] is True
    assert unpaired(document["days"][0])


def test_a_payload_only_difference_is_an_output_mismatch(replay: ReplayPlant) -> None:
    from pyracast.plants.numerics import forecast as released

    replay.register()

    def lifted(*args: Any, **options: Any) -> dict[str, object]:
        payload = released(*args, **options)
        if options["resolution_minutes"] == 60:
            noon = cast(list[dict[str, Any]], payload["intervals"])[12]
            noon["energy_mwh"] = (noon["energy_mwh"] or 0) + 1
        return payload

    with replay.monkeypatch.context() as patch:
        patch.setattr("pyracast.method_forecasts.payloads.forecast", lifted)
        replay.morning()
    replay.at(READ_AT)

    document = mismatched(replay, FIRST, FIRST, "--candidate", CANDIDATE)

    (mismatch,) = document["replay_check"]["mismatches"]
    assert (mismatch["inputs_equal"], mismatch["output_equal"]) == (True, False)


def test_a_damaged_stored_figure_is_an_output_mismatch_scored_as_missing(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)
    issue = replay.issue_on(FIRST)
    payloads = issue.payloads
    assert payloads is not None
    intervals = payloads["60"]["intervals"]
    intervals.append(dict(intervals[12]))
    rewrite(issue, payloads=payloads)

    document = mismatched(replay, FIRST, FIRST, "--candidate", CANDIDATE)

    (mismatch,) = document["replay_check"]["mismatches"]
    assert (mismatch["inputs_equal"], mismatch["output_equal"]) == (True, False)
    (day,) = document["days"]
    assert all("forecast" in day["a"]["score"]["variants"][key]["missing"] for key in VARIANTS)
    assert day["a"]["score"] == recorded_score(replay, FIRST)
    assert unpaired(day)


@pytest.mark.parametrize(
    ("damage", "fault"),
    [
        (lambda inputs: without(inputs, "site"), "KeyError"),
        (lambda inputs: inputs | {"target_days": []}, "ValueError"),
        (lambda inputs: inputs | {"weather_ids": None}, "TypeError"),
        (lambda inputs: inputs | {"meter_snapshot_ids": [True]}, "TypeError"),
        (lambda inputs: without(inputs, "history_sha256"), "KeyError"),
        (lambda inputs: without(inputs, "meter_sha256"), "KeyError"),
        (lambda inputs: without(inputs, "incident_revision_ids"), "KeyError"),
        (lambda inputs: without(inputs, "facts_sha256"), "KeyError"),
    ],
    ids=[
        "no-site",
        "no-target-days",
        "unpinned-weather",
        "not-an-id",
        "no-history-digest",
        "no-meter-digest",
        "facts-digest-without-outage-pins",
        "outage-pins-without-facts-digest",
    ],
)
def test_a_damaged_manifest_is_reported_without_its_content_and_the_span_continues(
    replay: ReplayPlant,
    damage: Callable[[dict[str, Any]], dict[str, Any]],
    fault: str,
) -> None:
    recorded_morning(replay)
    damaged = replay.issue_on(FIRST)
    rewrite(damaged, inputs=damage(damaged.inputs))

    text, _ = replay.replay(FIRST, SECOND, "--candidate", CANDIDATE)
    document = mismatched(replay, FIRST, SECOND, "--candidate", CANDIDATE)

    assert document["replay_check"]["recorded"] == 2
    assert document["replay_check"]["equal"] == 1
    assert document["replay_check"]["mismatches"] == [
        {
            "issue_id": damaged.pk,
            "day": FIRST.isoformat(),
            "inputs_equal": None,
            "output_equal": None,
            "error": fault,
        }
    ]
    assert [day["day"] for day in document["days"]] == [FIRST.isoformat(), SECOND.isoformat()]
    assert not unpaired(document["days"][1])
    assert text.splitlines()[1] == "MISMATCH: 1 of 2 recorded issues differ"
    assert "sha256" not in text.splitlines()[2]


def test_an_issue_of_a_later_release_is_reported_by_that_name_before_its_inputs_are_read(
    replay: ReplayPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_morning(replay)
    row = replay.issue_on(FIRST)
    rewrite(row, inputs=row.inputs | {"centre_runs": {"kept": "as only that release reads it"}})
    monkeypatch.setattr(replay_reads, "CENTRE_VERSIONS", {CANDIDATE: CENTRE_VERSIONS[CANDIDATE]})

    document = mismatched(replay, FIRST, FIRST, "--candidate", CANDIDATE)

    (mismatch,) = document["replay_check"]["mismatches"]
    assert (mismatch["issue_id"], mismatch["error"]) == (row.pk, "UnknownVersionError")
    assert unpaired(document["days"][0])


def test_a_mismatch_reaches_stderr_with_exit_status_one_after_the_full_report(
    replay: ReplayPlant, capsys: pytest.CaptureFixture[str]
) -> None:
    from pyracast.method_forecasts.management.commands.replay_forecast_method import Command
    from tests.support.forecast_replay import hourly_method

    recorded_morning(replay)
    replay.issue_with(hourly_method(VERSION, replay.issued_calls, share=0.9))
    argv = [
        "manage.py",
        "replay_forecast_method",
        *replay.arguments(FIRST, SECOND, "--candidate", CANDIDATE),
        "--json",
    ]

    with pytest.raises(SystemExit) as exited:
        Command().run_from_argv(argv)

    assert exited.value.code == 1
    captured = capsys.readouterr()
    assert len(json.loads(captured.out)["days"]) == 2
    assert captured.err.strip() == (
        "CommandError: Recorded issues did not replay to equal inputs and output."
    )


def test_a_recorded_slot_reads_the_vintages_it_had_and_a_missed_slot_is_a_stand_in(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)
    issue = replay.issue_on(FIRST)
    (morning_call,) = call_for(replay.issued_calls, (FIRST, SECOND))
    assert history_hours(morning_call, HISTORY_DAYS[1])
    realtime = set(
        EpiasSnapshot.objects.filter(source_kind="realtime_generation").values_list("pk", flat=True)
    )
    assert set(issue.inputs["meter_snapshot_ids"]) <= realtime
    replay.at(AFTER_SLOT)
    for day in HISTORY_DAYS:
        replay.meters(day, value="30", collected_at=AFTER_SLOT)
    chosen = HostedRun.objects.get(pk=issue.inputs["target_runs"]["icon_global"]["id"])
    assert chosen.run_time is not None
    hold_run(Member.ICON_GLOBAL, chosen.run_time, AFTER_SLOT, version=chosen.version + 1)
    revision = replay.capacity((Row(1, HISTORY_FROM, 70, 99), Row(2, SECOND, 76, 120)), AFTER_SLOT)
    start = local_hour(HISTORY_DAYS[1], 10)
    replay.outage(start, start + 2 * HOUR, recorded_at=AFTER_SLOT)
    EpiasConnection.objects.filter(pk=replay.connection.pk).update(enabled=False)
    issued_late(replay.issue_on(SECOND))
    replay.at(READ_AT)
    calls_before = len(replay.issued_calls)

    document = replay.replay_json(FIRST, SECOND, "--candidate", CANDIDATE)

    assert document["replay_check"] == {"recorded": 1, "equal": 1, "mismatches": []}
    recorded, missed = document["days"]
    assert recorded["inputs"]["kind"] == "recorded"
    assert recorded["a"]["capacity_revision"] == issue.capacity.revision != revision
    assert replay.issued_calls[calls_before] == replace(
        morning_call,
        target_days=(FIRST,),
        runs=tuple(r for r in morning_call.runs if r.day == FIRST),
    )
    assert missed["inputs"]["kind"] == "stand_in"
    assert missed["inputs"]["reason"] == "missed"
    assert missed["inputs"]["issue_id"] is None
    assert missed["a"]["capacity_revision"] == revision
    for key in VARIANTS:
        assert (
            document["summary"]["recorded"][key]["paired_days"]
            + (document["summary"]["recorded"][key]["unpaired_days"])
            == 1
        )
        assert (
            document["summary"]["stand_in"][key]["paired_days"]
            + (document["summary"]["stand_in"][key]["unpaired_days"])
            == 1
        )


def test_days_before_the_first_morning_are_listed_stand_ins_never_pooled_with_recorded_days(
    replay: ReplayPlant,
) -> None:
    replay.register()
    fixed_only, named = date(2026, 4, 3), date(2026, 4, 5)
    replay.named_runs(named, (Member.ICON_GLOBAL, Member.GFS), datetime(2026, 11, 1, tzinfo=UTC))
    fixed_history(fixed_only - DAY, 2)
    MethodSlotJob.objects.create(plant=replay.plant, slot_at=LIVE_SLOT, available_at=LIVE_SLOT)
    replay.at(READ_AT)

    document = replay.replay_json(fixed_only, named, "--candidate", CANDIDATE)
    text, _ = replay.replay(fixed_only, named, "--candidate", CANDIDATE)

    assert [day["inputs"]["kind"] for day in document["days"]] == ["stand_in"] * 3
    assert [day["inputs"]["reason"] for day in document["days"]] == ["before_first_morning"] * 3
    named_day, fixed_day = day_of(document, named), day_of(document, fixed_only)
    assert set(named_day["inputs"]["target_runs"]) == {"icon_global", "gfs_global"}
    assert named_day["a"]["status"] == named_day["b"]["status"] == "issued"
    assert named_day["a"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"] == 420
    assert fixed_day["inputs"]["target_runs"] == {}
    assert fixed_day["a"]["status"] == fixed_day["b"]["status"] == "too_few_members"
    assert fixed_day["a"]["score"] is None
    assert fixed_day["b"]["score"] is None
    assert unpaired(fixed_day)
    row = next(
        line
        for line in text.splitlines()
        if line.startswith(fixed_only.isoformat()) and " to " not in line
    )
    assert row.split()[1] == "PRE"
    assert row.endswith("A too_few_members · B too_few_members")
    assert "Days: REC 0 · PRE 3 · MIS 0" in text
    assert document["summary"].keys() == {"recorded", "stand_in"}
    for key in VARIANTS:
        assert document["summary"]["recorded"][key]["paired_days"] == 0
        assert document["summary"]["recorded"][key]["unpaired_days"] == 0
        assert document["summary"]["stand_in"][key]["unpaired_days"] == 3


def test_every_day_of_a_plant_without_a_morning_is_a_stand_in(replay: ReplayPlant) -> None:
    replay.register()
    replay.at(READ_AT)

    document = replay.replay_json(FIRST, MISSED, "--candidate", CANDIDATE)

    assert {day["inputs"]["kind"] for day in document["days"]} == {"stand_in"}
    assert {day["inputs"]["reason"] for day in document["days"]} == {"before_first_morning"}
    assert document["replay_check"] == {"recorded": 0, "equal": 0, "mismatches": []}


@pytest.mark.parametrize("records", [False, True], ids=["candidate", "records-time"])
def test_a_stand_in_day_with_no_meter_history_before_its_slot_is_listed_with_its_status(
    replay: ReplayPlant, records: bool
) -> None:
    replay.register()
    replay.capacity((Row(1, MISSED - DAY, 70, 92),), AFTER_SLOT - HOUR)
    if records:
        replay.capacity((Row(1, HISTORY_FROM, 70, 92),), AFTER_SLOT + HOUR)
    replay.at(READ_AT)
    options = ("--records-known-at", AFTER_SLOT.isoformat()) if records else ()

    document = replay.replay_json(MISSED - DAY, MISSED, "--candidate", CANDIDATE, *options)

    for day in document["days"]:
        arm = day["b"] if records else day["a"]
        assert (arm["status"], arm["error"]) == ("too_few_members", None)
        assert unpaired(day)
    calls = replay.candidate_calls if records else replay.issued_calls
    assert [call.meter for call in calls] == [(), ()]


def test_two_versions_pair_per_slot_on_the_same_hours_and_truth(replay: ReplayPlant) -> None:
    from pyracast.method_forecasts.as_issued_scores import VARIANTS as SCORED
    from pyracast.method_forecasts.as_issued_scores import DayScore, score_day

    recorded_morning(replay, status_on={SECOND: "too_few_members"})
    assert set(MethodIssue.objects.values_list("version", flat=True)) == {VERSION}
    replay.at(AFTER_SLOT)
    replay.named_runs(MISSED, (Member.ICON_GLOBAL, Member.GFS), AFTER_SLOT)
    replay.at(READ_AT)
    evidence: list[DayEvidence] = []

    def spy(day: DayEvidence) -> DayScore:
        evidence.append(day)
        return score_day(day)

    replay.monkeypatch.setattr("pyracast.method_forecasts.replay_reads.score_day", spy)

    document = replay.replay_json(FIRST, MISSED, "--candidate", CANDIDATE)

    for day in (FIRST, MISSED):
        a, b = [item for item in evidence if item.day == day]
        for variant in SCORED:
            assert a.hours(variant) == b.hours(variant)
            assert a.meter(variant) == b.meter(variant)
        assert (a.plan, a.outage_hours) == (b.plan, b.outage_hours)
    paired, refused, missed = document["days"]
    a = paired["a"]["score"]["variants"]
    b = paired["b"]["score"]["variants"]
    for key in VARIANTS:
        assert a[key]["forecast_mwh"] == 420
        assert b[key]["forecast_mwh"] == 210
        metered = Decimal(repr(a[key]["meter_mwh"]))
        error_a, error_b = Decimal(420) - metered, Decimal(210) - metered
        assert paired["pairs"][key] == {
            "absolute_error_change_mwh": float(abs(error_b) - abs(error_a)),
            "error_change_mwh": float(error_b - error_a),
        }
        group = document["summary"]["recorded"][key]
        assert (group["paired_days"], group["unpaired_days"]) == (1, 1)
        assert group["a"]["scored"]["forecast"]["daily_mae_mwh"] == float(abs(error_a))
        assert group["a"]["scored"]["forecast"]["daily_bias_mwh"] == float(error_a)
        assert group["b"]["scored"]["forecast"]["daily_mae_mwh"] == float(abs(error_b))
        assert group["b"]["scored"]["forecast"]["daily_bias_mwh"] == float(error_b)
        assert group["absolute_error_change_sum_mwh"] == float(abs(error_b) - abs(error_a))
        assert (group["b_closer"], group["a_closer"], group["equal"]) == (
            int(abs(error_b) < abs(error_a)),
            int(abs(error_b) > abs(error_a)),
            0,
        )
        stand_in = document["summary"]["stand_in"][key]
        assert (stand_in["paired_days"], stand_in["unpaired_days"]) == (0, 1)
    assert refused["b"]["status"] == "too_few_members"
    assert refused["b"]["score"] is None
    assert unpaired(refused)
    assert missed["a"]["status"] == missed["b"]["status"] == "issued"
    assert missed["a"]["score"]["variants"]["settlement_all_hours"]["meter_mwh"] is None
    assert unpaired(missed)


def test_two_versions_are_compared_by_the_hour_within_the_chosen_tolerance(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)
    pick = ("--candidate", CANDIDATE)

    usual = replay.replay_json(FIRST, FIRST, *pick)
    wider = replay.replay_json(FIRST, FIRST, *pick, "--tolerance-percent", "10")

    # A forecasts 70 MW and B 35 MW in six hours and nothing in the rest; the meter reads 19 MWh.
    hours = usual["days"][0]["a"]["score"]["variants"][WHOLE]["hours"]
    idle = hours - 6
    assert usual["hourly"]["tolerance_percent"] == 8
    figures = usual["hourly"]["summary"]["recorded"]["variants"][WHOLE]
    assert usual["hourly"]["days"] == [
        {
            "day": FIRST.isoformat(),
            "variants": usual["hourly"]["summary"]["recorded"]["variants"],
        }
    ]
    assert (figures["paired_hours"], figures["missing_hours"]) == (hours, 0)
    assert figures["a"] == {
        "mean_absolute_error_mw": round((6 * 51 + idle * 19) / hours, 4),
        "mean_error_mw": round((6 * 51 - idle * 19) / hours, 4),
        "beyond_tolerance_mwh": round(6 * (51 - 5.6) + idle * 19, 4),
    }
    assert figures["b_less_a"] == {
        "mean_absolute_error_mw": round(-6 * 35 / hours, 4),
        "mean_error_mw": round(-6 * 35 / hours, 4),
        "beyond_tolerance_mwh": round(-6 * (35 - 2.8), 4),
    }
    wider_figures = wider["hourly"]["summary"]["recorded"]["variants"][WHOLE]
    assert wider_figures["a"]["beyond_tolerance_mwh"] == round(6 * (51 - 7) + idle * 19, 4)
    assert usual["summary"] == wider["summary"]


def without_night_hour(days: tuple[DayForecast, ...]) -> tuple[DayForecast, ...]:
    *first, last = days
    return (*first, replace(last, hours=last.hours[1:]))


def wrong_day(days: tuple[DayForecast, ...]) -> tuple[DayForecast, ...]:
    return (replace(days[0], day=days[0].day + DAY),)


def extra_day(days: tuple[DayForecast, ...]) -> tuple[DayForecast, ...]:
    return (*days, replace(days[-1], day=days[-1].day + DAY))


@pytest.mark.parametrize(
    "reshape",
    [without_night_hour, wrong_day, extra_day],
    ids=["missing-night-hour", "wrong-day", "extra-day"],
)
def test_a_candidate_output_the_morning_would_refuse_is_a_method_error(
    replay: ReplayPlant, reshape: Callable[[tuple[DayForecast, ...]], tuple[DayForecast, ...]]
) -> None:
    recorded_morning(replay, reshape=reshape)

    document = replay.replay_json(FIRST, FIRST, "--candidate", CANDIDATE)

    (day,) = document["days"]
    assert day["b"]["status"] == "method_error"
    assert day["b"]["score"] is None
    assert day["a"]["score"] is not None
    assert unpaired(day)


def masked_history(day: date) -> tuple[datetime, datetime]:
    start = local_hour(day, 10)
    return start, start + 2 * HOUR


def counts() -> tuple[int, ...]:
    return tuple(
        model.objects.count()
        for model in (MethodIssue, IncidentRevision, PlantCapacity, HostedRun, EpiasSnapshot)
    )


def test_a_later_outage_record_changes_only_arm_b_and_nothing_is_written(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)
    replay.at(AFTER_SLOT)
    replay.named_runs(MISSED, (Member.ICON_GLOBAL, Member.GFS), AFTER_SLOT)
    start, end = masked_history(HISTORY_DAYS[1])
    replay.outage(start, end, recorded_at=LATE_RECORD)
    revision = replay.capacity(FACTS, LATE_RECORD)
    replay.at(READ_AT)
    before = counts()
    calls = len(replay.issued_calls)
    (morning_call,) = call_for(replay.issued_calls, (FIRST, SECOND))

    document = replay.replay_json(FIRST, MISSED, "--records-known-at", RECORDS_AT.isoformat())
    text, _ = replay.replay(FIRST, MISSED, "--records-known-at", RECORDS_AT.isoformat())

    assert counts() == before
    replayed = replay.issued_calls[calls:]
    recorded_a, recorded_b = replayed[0], replayed[1]
    assert recorded_a == replace(
        morning_call,
        target_days=(FIRST,),
        runs=tuple(r for r in morning_call.runs if r.day == FIRST),
    )
    masked = {start, start + HOUR}
    assert masked <= history_hours(recorded_a, HISTORY_DAYS[1])
    assert not masked & history_hours(recorded_b, HISTORY_DAYS[1])
    first = day_of(document, FIRST)
    assert first["b"]["capacity_revision"] == revision
    assert first["b"]["outages_known_at"] == RECORDS_AT.isoformat()
    assert not unpaired(first)
    stand_in_a, stand_in_b = replayed[-2], replayed[-1]
    assert stand_in_a.target_days == stand_in_b.target_days == (MISSED,)
    assert masked <= history_hours(stand_in_a, HISTORY_DAYS[1])
    assert not masked & history_hours(stand_in_b, HISTORY_DAYS[1])
    assert document["arms"]["b"] == {"version": VERSION, "records_known_at": RECORDS_AT.isoformat()}
    assert f" records known at {RECORDS_AT.isoformat()}" in text.splitlines()


def test_incomplete_recorded_pins_keep_original_stop_exclusions_via_union_fallback(
    replay: ReplayPlant,
) -> None:
    replay.register()
    snaps = {
        day: replay.meters(day, kind="realtime_generation", value="20") for day in HISTORY_DAYS
    }
    start = local_hour(HISTORY_DAYS[1], 0)
    known = replay.outage(start, start + 24 * HOUR, recorded_at=LIVE_SLOT - HOUR)
    replay.morning()
    stopped_snap_id = snaps[HISTORY_DAYS[1]].pk
    for target in (FIRST, SECOND):
        legacy = replay.issue_on(target)
        updated = dict(legacy.inputs)
        pre_exclusion_snapshot_ids = updated.pop("pre_exclusion_snapshot_ids")
        assert pre_exclusion_snapshot_ids == [stopped_snap_id]
        updated["meter_snapshot_ids"] = [
            sid for sid in updated["meter_snapshot_ids"] if sid != stopped_snap_id
        ]
        rewrite(legacy, inputs=updated)
    replay.at(AFTER_SLOT)
    replay.named_runs(MISSED, (Member.ICON_GLOBAL, Member.GFS), AFTER_SLOT)
    replay.meters(FIRST)
    replay.cancel(known, LATE_RECORD)
    replay.at(READ_AT)
    calls = len(replay.issued_calls)

    document = replay.replay_json(FIRST, MISSED, "--records-known-at", RECORDS_AT.isoformat())

    assert document["replay_check"]["equal"] == 2
    first = day_of(document, FIRST)
    assert first["b"]["status"] == "issued"
    assert not unpaired(first)
    assert day_of(document, SECOND)["b"]["status"] == "issued"
    replayed = replay.issued_calls[calls:]
    recorded_a, recorded_b = replayed[0], replayed[1]
    assert history_hours(recorded_a, HISTORY_DAYS[1]) == set()
    assert history_hours(recorded_b, HISTORY_DAYS[1]) == set()
    stand_in_a, stand_in_b = replayed[-2], replayed[-1]
    assert history_hours(stand_in_a, HISTORY_DAYS[1]) == set()
    assert history_hours(stand_in_b, HISTORY_DAYS[1])


def test_a_later_capacity_revision_gives_arm_b_its_dated_facts(replay: ReplayPlant) -> None:
    recorded_morning(replay)
    revised = (Row(1, HISTORY_FROM, 70, 99), Row(2, SECOND, 76, 120))
    revision = replay.capacity(revised, AFTER_SLOT)
    replay.at(READ_AT)
    calls = len(replay.issued_calls)
    issue = replay.issue_on(FIRST)

    document = replay.replay_json(FIRST, FIRST, "--records-known-at", RECORDS_AT.isoformat())

    a, b = replay.issued_calls[calls:]
    assert [fact.dc_mw for fact in a.plant.facts_by_date] == [92, 100]
    assert [fact.dc_mw for fact in b.plant.facts_by_date] == [99, 120]
    (day,) = document["days"]
    assert day["a"]["capacity_revision"] == issue.capacity.revision
    assert day["b"]["capacity_revision"] == revision


def test_a_corrected_capacity_also_judges_whether_a_planned_hour_produced(
    replay: ReplayPlant,
) -> None:
    replay.register()
    day = HISTORY_DAYS[1]
    start = local_hour(day, 10)
    assert replay.outage(start, start + 2 * HOUR, recorded_at=start - 24 * HOUR).planned
    for known in HISTORY_DAYS:
        replay.meters(known, kind="realtime_generation", value="1.5")
    replay.morning()
    replay.capacity((Row(1, HISTORY_FROM, 40, 50), Row(2, SECOND, 40, 51)), AFTER_SLOT)
    replay.at(READ_AT)
    calls = len(replay.issued_calls)

    replay.replay_json(FIRST, FIRST, "--records-known-at", RECORDS_AT.isoformat())

    a, b = replay.issued_calls[calls:]
    planned = {start, start + HOUR}
    assert not planned & history_hours(a, day)
    assert planned <= history_hours(b, day)


def test_a_records_time_before_the_first_capacity_revision_is_never_given_another(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)
    replay.at(AFTER_SLOT)
    replay.named_runs(MISSED, (Member.ICON_GLOBAL, Member.GFS), AFTER_SLOT)
    replay.at(READ_AT)
    earliest = PlantCapacity.objects.filter(plant=replay.plant).order_by("recorded_at").first()
    assert earliest is not None
    before = (earliest.recorded_at - DAY).isoformat()

    document = replay.replay_json(FIRST, MISSED, "--records-known-at", before)

    for day in document["days"]:
        assert day["b"]["status"] == "records_unavailable"
        assert day["b"]["capacity_revision"] is None
        assert unpaired(day)


def test_a_records_time_whose_capacity_moves_the_history_start_is_unavailable_on_recorded_days(
    replay: ReplayPlant,
) -> None:
    recorded_morning(replay)
    replay.capacity((Row(1, HISTORY_FROM + 30 * DAY, 70, 92), Row(2, SECOND, 76, 100)), AFTER_SLOT)
    replay.at(READ_AT)

    document = replay.replay_json(FIRST, FIRST, "--records-known-at", RECORDS_AT.isoformat())

    (day,) = document["days"]
    assert day["b"]["status"] == "records_unavailable"
    assert unpaired(day)


def test_a_records_time_before_any_outage_record_passes_no_outage_on_a_stand_in_day(
    replay: ReplayPlant,
) -> None:
    replay.register()
    for day in HISTORY_DAYS:
        replay.meters(day, kind="realtime_generation", value="20")
    start, end = masked_history(HISTORY_DAYS[1])
    records_at = LIVE_SLOT - 2 * HOUR
    replay.outage(start, end, recorded_at=LIVE_SLOT - HOUR)
    replay.named_runs(MISSED, (Member.ICON_GLOBAL, Member.GFS), AFTER_SLOT)
    replay.at(READ_AT)

    replay.replay_json(MISSED, MISSED, "--records-known-at", records_at.isoformat())

    stand_in_a, stand_in_b = replay.issued_calls[-2:]
    assert not {start, start + HOUR} & history_hours(stand_in_a, HISTORY_DAYS[1])
    assert {start, start + HOUR} <= history_hours(stand_in_b, HISTORY_DAYS[1])


def test_outage_records_pinned_in_the_manifest_are_arm_as_records(replay: ReplayPlant) -> None:
    start = local_hour(HISTORY_DAYS[1], 0)
    read = replay.outage(start, start + 24 * HOUR, recorded_at=LIVE_SLOT - HOUR)
    recorded_morning(replay)
    replay.cancel(read, LIVE_SLOT - HOUR / 2)
    replay.at(READ_AT)

    document = replay.replay_json(FIRST, FIRST, "--records-known-at", RECORDS_AT.isoformat())

    (day,) = document["days"]
    assert day["inputs"]["outages"] == "pinned"
    assert day["b"]["status"] == "issued"
    assert document["replay_check"]["equal"] == 1


def test_an_issue_made_before_read_pins_reads_its_outages_by_receipt_time(
    replay: ReplayPlant,
) -> None:
    start = local_hour(HISTORY_DAYS[1], 0)
    read = replay.outage(start, start + 24 * HOUR, recorded_at=LIVE_SLOT - HOUR)
    recorded_morning(replay)
    for target in (FIRST, SECOND):
        issue = replay.issue_on(target)
        rewrite(issue, inputs=without(issue.inputs, "incident_revision_ids", "facts_sha256"))
    replay.cancel(read, LATE_RECORD)
    replay.at(READ_AT)
    calls = len(replay.issued_calls)

    document = replay.replay_json(FIRST, SECOND, "--records-known-at", RECORDS_AT.isoformat())

    assert document["replay_check"] == {"recorded": 2, "equal": 2, "mismatches": []}
    replayed = replay.issued_calls[calls:]
    assert len(replayed) == 4
    assert history_hours(replayed[0], HISTORY_DAYS[1]) == set()
    assert history_hours(replayed[1], HISTORY_DAYS[1]) == set()
    for day in document["days"]:
        assert day["inputs"]["outages"] == "receipt_time"
        assert day["b"]["status"] == "issued"
        assert not unpaired(day)


def test_adjacent_outage_records_still_held_at_the_records_time_keep_arm_b_available(
    replay: ReplayPlant,
) -> None:
    replay.register()
    for day in HISTORY_DAYS:
        replay.meters(day, kind="realtime_generation", value="20")
    start = local_hour(HISTORY_DAYS[1], 10)
    replay.outage(start, start + HOUR, recorded_at=LIVE_SLOT - HOUR)
    replay.outage(start + HOUR, start + 2 * HOUR, recorded_at=LIVE_SLOT - HOUR)
    replay.morning()
    replay.meters(FIRST)
    replay.at(READ_AT)

    document = replay.replay_json(FIRST, FIRST, "--records-known-at", RECORDS_AT.isoformat())

    (day,) = document["days"]
    assert day["b"]["status"] == "issued"
    assert day["pairs"]["settlement_all_hours"] == {
        "absolute_error_change_mwh": 0.0,
        "error_change_mwh": 0.0,
    }


def test_unchanged_partial_records_give_arm_b_the_capacity_in_service_arm_a_read(
    replay: ReplayPlant,
) -> None:
    replay.outage(
        local_hour(HISTORY_DAYS[1], 0),
        None,
        recorded_at=LIVE_SLOT - HOUR,
        effect="reduced_capacity",
        panels_mw=80,
    )
    recorded_morning(replay)
    calls = len(replay.issued_calls)

    replay.replay_json(FIRST, FIRST, "--records-known-at", RECORDS_AT.isoformat())

    a, b = replay.issued_calls[calls:]
    assert [(fact.first_day, fact.dc_mw) for fact in a.plant.facts_by_date] == [
        (HISTORY_FROM, 92),
        (HISTORY_DAYS[1], 80),
        (SECOND, 80),
    ]
    assert b.plant.facts_by_date == a.plant.facts_by_date
    assert history_hours(b, HISTORY_DAYS[1]) == history_hours(a, HISTORY_DAYS[1])


def test_a_later_report_of_only_the_target_day_reaches_the_stand_in_arm_b(
    replay: ReplayPlant,
) -> None:
    replay.register()
    for day in HISTORY_DAYS:
        replay.meters(day, kind="realtime_generation", value="20")
    replay.named_runs(MISSED, (Member.ICON_GLOBAL, Member.GFS), AFTER_SLOT)
    replay.outage(
        local_hour(MISSED, 0),
        local_hour(MISSED + DAY, 0),
        recorded_at=RECORDS_AT - HOUR,
        effect="reduced_capacity",
        panels_mw=80,
    )
    replay.at(READ_AT)

    replay.replay_json(MISSED, MISSED, "--records-known-at", RECORDS_AT.isoformat())

    stand_in_a, stand_in_b = replay.issued_calls[-2:]
    assert (MISSED, 80) not in [
        (fact.first_day, fact.dc_mw) for fact in stand_in_a.plant.facts_by_date
    ]
    assert (MISSED, 80) in [(fact.first_day, fact.dc_mw) for fact in stand_in_b.plant.facts_by_date]


@pytest.mark.parametrize("records", [False, True], ids=["candidate", "records-time"])
def test_a_preparation_that_fails_is_that_arms_method_error_and_the_span_continues(
    replay: ReplayPlant, records: bool
) -> None:
    from pyracast.method_forecasts.inputs import RecordedCall

    recorded_morning(replay)
    issued_records = RecordedCall.prepare

    def counterfactual_refused(
        call: RecordedCall, *, incident_revision_ids: list[int] | None = None, **_later: Any
    ) -> Any:
        if incident_revision_ids is not None:
            raise ValueError("The outage records cannot be applied.")
        return issued_records(call)

    def stand_in_refused(*args: Any, **options: Any) -> Any:
        raise ValueError("The outage records cannot be applied.")

    replay.monkeypatch.setattr(RecordedCall, "prepare", counterfactual_refused)
    replay.monkeypatch.setattr("pyracast.method_forecasts.replay_reads.prepare", stand_in_refused)
    options = (
        ("--records-known-at", RECORDS_AT.isoformat()) if records else ("--candidate", CANDIDATE)
    )

    document = replay.replay_json(FIRST, MISSED, *options)

    recorded, missed = day_of(document, FIRST), day_of(document, MISSED)
    assert recorded["a"]["status"] == "issued"
    assert recorded["b"]["status"] == ("method_error" if records else "issued")
    assert recorded["b"]["error"] == ("ValueError" if records else None)
    assert missed["a"]["status"] == missed["b"]["status"] == "method_error"
    assert missed["a"]["error"] == missed["b"]["error"] == "ValueError"
    assert missed["inputs"]["target_runs"] == {}
    assert unpaired(missed)
    assert document["replay_check"]["equal"] == 2


def test_an_arm_b_that_cannot_run_names_the_records_it_would_have_read(
    replay: ReplayPlant,
) -> None:
    from pyracast.plants.capacity import assumed_array_for_mounting
    from pyracast.plants.models import MountingType

    fixed = (assumed_array_for_mounting(MountingType.FIXED),)
    recorded_morning(replay)
    records = replay.capacity((Row(1, HISTORY_FROM, 70, 99, arrays=fixed),), RECORDS_AT - HOUR)
    current = replay.capacity((Row(1, HISTORY_FROM, 70, 95, arrays=fixed),), RECORDS_AT + HOUR)
    damaged = replay.issue_on(FIRST)
    rewrite(damaged, inputs=without(damaged.inputs, "site"))

    document = mismatched(replay, FIRST, MISSED, "--records-known-at", RECORDS_AT.isoformat())

    known_at = RECORDS_AT.isoformat()
    first, missed = day_of(document, FIRST), day_of(document, MISSED)
    assert (first["b"]["status"], first["b"]["error"]) == ("method_error", "KeyError")
    assert missed["a"]["status"] == missed["b"]["status"] == "undeclared_array_direction"
    assert missed["a"]["capacity_revision"] == current
    for day in (first, missed):
        assert day["b"]["capacity_revision"] == records
        assert day["b"]["capacity_known_at"] == day["b"]["outages_known_at"] == known_at
        assert unpaired(day)


def fixed_mounting(replay: ReplayPlant) -> datetime:
    from dataclasses import replace

    from pyracast.plants.capacity import assumed_array_for_mounting, capacity_rows, latest_capacity
    from pyracast.plants.models import MountingType
    from tests.support.method_issues import enrol_capacity

    latest = latest_capacity(replay.plant.pk)
    assert latest is not None
    rows = tuple(
        replace(row, arrays=(assumed_array_for_mounting(MountingType.FIXED),))
        for row in capacity_rows(latest)
    )
    enrol_capacity(replay.plant, replay.system.admin, READ_AT - DAY, rows)
    return READ_AT


def before_the_facts(replay: ReplayPlant) -> datetime:
    return replay.facts.recorded_at - DAY


@pytest.mark.parametrize(
    ("refuse", "status"),
    [(fixed_mounting, "undeclared_array_direction"), (before_the_facts, "facts_incomplete")],
    ids=["fixed-mounting", "no-facts-yet"],
)
def test_a_stand_in_the_past_day_estimate_would_refuse_carries_its_refusal(
    replay: ReplayPlant, refuse: Callable[[ReplayPlant], datetime], status: str
) -> None:
    replay.register()
    now = refuse(replay)
    replay.at(now)
    day = now.date() - 2 * DAY

    document = replay.replay_json(day, day, "--candidate", CANDIDATE)

    (replayed,) = document["days"]
    assert replayed["a"]["status"] == replayed["b"]["status"] == status
    assert replayed["a"]["score"] is None
    assert unpaired(replayed)


def statements_of(replay: ReplayPlant, last: date) -> list[str]:
    options = ("--candidate", CANDIDATE, "--records-known-at", RECORDS_AT.isoformat())
    with CaptureQueriesContext(connection) as captured:
        replay.replay_json(SPAN_START, last, *options)
    return [query["sql"] for query in captured.captured_queries]


SPAN_START = date(2026, 11, 10)
# Measured on the stand-in fixture below with both arms preparing; a constant per replayed day.
STATEMENTS_PER_DAY = 11


@pytest.fixture
def no_provider(replay: ReplayPlant) -> Iterator[list[httpx.Request]]:
    from tests.support.method_issues import weather_transport

    sent = weather_transport(replay.monkeypatch)

    def refuse() -> None:
        raise AssertionError("The replay must not read the access configuration.")

    replay.monkeypatch.setattr("pyracast.openmeteo.access.configured_access", refuse)
    replay.monkeypatch.setattr(
        "pyracast.method_forecasts.retrospective_runtime.configured_access", refuse
    )
    yield sent
    assert sent == []


def test_the_replay_reads_one_snapshot_writes_nothing_and_grows_by_a_constant_per_day(
    replay: ReplayPlant, no_provider: list[httpx.Request]
) -> None:
    replay.register()
    fixed_history(SPAN_START - 60 * DAY, 60)
    replay.at(READ_AT)

    one = statements_of(replay, SPAN_START)
    two = statements_of(replay, SPAN_START + DAY)
    four = statements_of(replay, SPAN_START + 3 * DAY)

    for statements in (one, two, four):
        snapshot = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        assert sum(snapshot in statement for statement in statements) == 1
        assert not [
            statement
            for statement in statements
            if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
    per_day = len(two) - len(one)
    assert len(four) - len(two) == 2 * per_day
    assert per_day <= STATEMENTS_PER_DAY


def test_the_replay_keeps_no_days_inputs_beyond_that_day(
    replay: ReplayPlant, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.inputs import prepare
    from pyracast.method_forecasts.retrospective import latest_facts
    from pyracast.method_forecasts.retrospective_runtime import past_weather_site
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.capacity import latest_capacity
    from tests.support.forecast_replay import hourly_method

    replay.issue_with(hourly_method(VERSION, None))
    replay.candidate_with(hourly_method(CANDIDATE, None, share=0.5))
    fixed_history(SPAN_START - 60 * DAY, 60)
    replay.at(READ_AT)
    settings.DEBUG = False

    def peak(last: date) -> int:
        tracemalloc.start()
        try:
            replay.replay_json(SPAN_START, last, "--candidate", CANDIDATE)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    peak(SPAN_START)
    one_day, four_days = peak(SPAN_START), peak(SPAN_START + 3 * DAY)
    plant = Plant.objects.select_related("region").get(pk=replay.plant.pk)
    facts = latest_facts(plant, READ_AT)
    capacity = latest_capacity(plant.pk, as_of=READ_AT)
    assert facts is not None
    assert capacity is not None
    slot = datetime(2026, 11, 9, 5, 40, tzinfo=UTC)
    site = past_weather_site(plant, facts, capacity, slot, Mode.PAID, "net_export")
    tracemalloc.start()
    try:
        held = tracemalloc.get_traced_memory()[0]
        prepared = prepare(site, READ_AT, {}, target_days=(SPAN_START,), meter_known_by=READ_AT)
        one_preparation = tracemalloc.get_traced_memory()[0] - held
    finally:
        tracemalloc.stop()
    assert prepared.inputs.history
    assert four_days - one_day < one_preparation


def refusal(replay: ReplayPlant, first: date, last: date, *options: str) -> str:
    text, error = replay.replay(first, last, *options)
    assert error is not None
    assert error.returncode == 2
    assert text == ""
    return str(error)


def test_the_command_refuses_what_it_cannot_replay(replay: ReplayPlant) -> None:
    replay.register()
    replay.at(READ_AT)
    yesterday, today = date(2026, 12, 1), date(2026, 12, 2)
    pick = ("--candidate", CANDIDATE)
    member = replay.arguments(yesterday, yesterday, *pick)
    member[1] = replay.system.member.username

    with pytest.raises(CommandError) as refused:
        call_command("replay_forecast_method", *member)
    assert refused.value.returncode == 2
    assert str(refused.value) == "An active platform administrator is required."

    assert refusal(replay, yesterday, yesterday - DAY, *pick) == "--from must not be after --to."
    assert refusal(replay, yesterday - 31 * DAY, yesterday, *pick) == (
        "The span must be between 1 and 31 days."
    )
    assert refusal(replay, yesterday, today, *pick) == "Choose days before today."
    two_arms = "Give --candidate or --records-known-at: the replay compares two arms."
    assert refusal(replay, yesterday, yesterday) == two_arms
    assert refusal(replay, yesterday, yesterday, "--candidate", VERSION) == two_arms
    assert refusal(replay, yesterday, yesterday, "--records-known-at", "2026-12-01T08:00:00") == (
        "--records-known-at must carry a UTC offset."
    )
    assert refusal(
        replay, yesterday, yesterday, "--records-known-at", (READ_AT + HOUR).isoformat()
    ) == ("--records-known-at must not be after the read time.")
    for tolerance in ("-1", "101", "nan", "abc"):
        assert refusal(replay, yesterday, yesterday, *pick, f"--tolerance-percent={tolerance}") == (
            "--tolerance-percent must be a finite number between 0 and 100."
        )
    _, unknown = replay.replay(yesterday, yesterday, "--candidate", "unknown-version")
    assert "invalid choice: 'unknown-version'" in str(unknown)
    zone = "The day-ahead decision time is defined only for plants in Europe/Istanbul."
    current = PlantConfiguration.objects.filter(pk=replay.configuration.pk)
    replace_rows(current, timezone="Europe/Berlin")
    assert refusal(replay, yesterday, yesterday, *pick) == zone
    replace_rows(current, timezone="Europe/Istanbul")
    Region.objects.filter(pk=replay.system.region.pk).update(timezone="Europe/Berlin")
    assert refusal(replay, yesterday, yesterday, *pick) == zone
    Region.objects.filter(pk=replay.system.region.pk).update(
        timezone="Europe/Istanbul", deleted_at=READ_AT
    )
    assert refusal(replay, yesterday, yesterday, *pick) == (
        f"Active plant {replay.plant.pk} not found."
    )


def test_the_report_names_no_customer(replay: ReplayPlant) -> None:
    recorded_morning(replay)
    Plant.objects.filter(pk=replay.plant.pk).update(name="Kestrel Ridge Solar")
    replay.system.tenant.name = "Harbour Light Energy"
    replay.system.tenant.save(update_fields=("name",))
    Region.objects.filter(pk=replay.system.region.pk).update(name="Amber Valley")

    text, _ = replay.replay(FIRST, MISSED, "--candidate", CANDIDATE)
    document = replay.replay_json(FIRST, MISSED, "--candidate", CANDIDATE)

    def keys(value: object) -> Iterator[str]:
        if isinstance(value, dict):
            for key, item in value.items():
                yield key
                yield from keys(item)
        elif isinstance(value, list):
            for item in value:
                yield from keys(item)

    for output in (text, json.dumps(document)):
        for name in ("Kestrel Ridge Solar", "Harbour Light Energy", "Amber Valley"):
            assert name not in output
        assert "latitude" not in output
        assert "longitude" not in output
    assert not {"name", "latitude", "longitude", "site"} & set(keys(document))


@pytest.mark.parametrize("dual", [False, True])
def test_the_released_method_reproduces_its_stored_rows_through_postgresql(
    replay: ReplayPlant,
    *,
    dual: bool,
) -> None:
    from pyracast.forecast_method.contract import Site
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.inputs import Prepared, WeatherSite
    from pyracast.method_forecasts.replay_reads import output_reproduced, run_arm
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.comparison_figure import issued_hourly_forecast
    from tests.support.method_issues import capacity_of
    from tests.support.open_blend import fixed_weather_inputs

    targets = (date(2026, 11, 30), date(2026, 12, 1))
    inputs = fixed_weather_inputs(targets, 395, Site(39, 35, 1000), "Europe/Istanbul")
    if dual:
        (layout,) = inputs.plant.layouts_by_date
        (array,) = layout.arrays
        following = replace(
            layout, first_day=targets[1], arrays=(replace(array, mount=DualAxisMount()),)
        )
        inputs = replace(inputs, plant=replace(inputs.plant, layouts_by_date=(layout, following)))
    site = WeatherSite(
        inputs.plant,
        replay.facts,
        capacity_of(replay.plant),
        inputs.slot_at,
        Mode.PAID,
        "net_export",
    )
    days = [day.isoformat() for day in targets]
    prepared = Prepared(
        inputs,
        {"as_of": inputs.slot_at.isoformat()},
        {day: {} for day in days},
        {day: {} for day in days},
        0,
    )
    replay.at(inputs.slot_at)
    MethodIssue.objects.bulk_create(
        issue.compute_rows(site, replay.configuration, prepared, lambda: 0.0)
    )

    stored = list(
        MethodIssue.objects.filter(plant=replay.plant, status="issued").order_by("target_date")
    )
    assert [(row.target_date, row.version) for row in stored] == [
        (target, "open-blend-v7") for target in targets
    ]
    if dual:
        assert stored[1].diagnostics["correction_withheld"] == "dual_axis"
        assert "centre_runs" not in stored[1].inputs
        assert stored[0].diagnostics.get("correction_withheld") != "dual_axis"
    for row in stored:
        replayed = run_arm(row.version, prepared, site, row.target_date)
        assert replayed.day is not None, replayed.error
        figure = issued_hourly_forecast(row, context="replay_forecast_method")
        assert figure
        assert output_reproduced(row.steps, figure, replayed.day)


def test_the_command_offers_the_candidate_from_the_registry(replay: ReplayPlant) -> None:
    replay.at(READ_AT)
    yesterday = date(2026, 12, 1)
    arguments = replay.arguments(yesterday, yesterday, "--candidate", "open-blend-v6")
    arguments[1] = replay.system.member.username

    with pytest.raises(CommandError) as refused:
        call_command("replay_forecast_method", *arguments)

    assert refused.value.returncode == 2
    assert str(refused.value) == "An active platform administrator is required."


def test_layout_digest_pins_layout_while_pre_migration_issues_replay_equal(
    replay: ReplayPlant,
) -> None:
    from django.urls import reverse

    from pyracast.method_forecasts.inputs import recorded_inputs_match
    from pyracast.plants.capacity import current_capacity
    from tests.support.api import verified_admin
    from tests.support.forecast_replay import prepare_recorded_issue

    recorded_morning(replay)
    issue = replay.issue_on(FIRST)
    assert "layout_sha256" in issue.inputs
    assert isinstance(issue.inputs["layout_sha256"], str)
    assert len(issue.inputs["layout_sha256"]) == 64

    # Pre-migration issue dict without layout_sha256 still replays equal.
    legacy_inputs = without(issue.inputs, "layout_sha256")
    rewrite(issue, inputs=legacy_inputs)
    legacy_issue = MethodIssue.objects.select_related("capacity", "facts").get(pk=issue.pk)
    assert recorded_inputs_match(legacy_issue, prepare_recorded_issue(legacy_issue))

    # Restore layout_sha256, then declare a second PlantCapacity with equal limits and changed
    # layout; replaying the post-migration issue against that capacity must fail to match.
    rewrite(issue, inputs={**legacy_inputs, "layout_sha256": issue.inputs["layout_sha256"]})
    pinned = MethodIssue.objects.select_related("capacity", "facts").get(pk=issue.pk)
    assert recorded_inputs_match(pinned, prepare_recorded_issue(pinned))

    admin_client, _ = verified_admin()
    cap = current_capacity(replay.plant.pk)
    first_row = cap.rows.order_by("first_day").first()
    assert first_row is not None
    url = reverse("admin:workspace_plant_layout", args=(replay.system.region.pk, first_row.entry))
    saved = admin_client.post(
        url,
        {
            "expected_revision": str(cap.revision),
            "export_limit_mode": "value",
            "export_limit_mw": str(first_row.export_limit_mw),
            "inverter_capacity_mw": "",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "1",
            "arrays-0-placement": "ground",
            "arrays-0-mount": "single_axis",
            "arrays-0-axis_azimuth": "180",
            "arrays-0-gcr": "0.40",
            "arrays-0-max_angle": "55",
            "arrays-0-backtrack": "yes",
            "arrays-0-gamma_pdc": "-0.0035",
            "arrays-0-thermal_class": "freestanding",
            "stations-TOTAL_FORMS": "0",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "form_action": "save",
        },
    )
    assert saved.status_code == 302, saved.content
    changed_cap = current_capacity(replay.plant.pk)
    assert changed_cap.pk != pinned.capacity_id
    other_replay = prepare_recorded_issue(pinned, capacity=changed_cap)
    assert other_replay.manifest["facts_sha256"] == pinned.inputs["facts_sha256"]
    assert other_replay.manifest["layout_sha256"] != pinned.inputs["layout_sha256"]
    assert not recorded_inputs_match(pinned, other_replay)


def _seed_real_history_for_replay(
    replay: ReplayPlant,
    *,
    export_limit_mw: float,
    dc_mw: float,
    use_roof: bool,
    record_version: str | None,
) -> None:
    from hashlib import sha256
    from math import cos, pi

    from pyracast.method_forecasts.gate import gate_run
    from pyracast.plants.capacity import CapacityArray
    from pyracast.plants.models import ArrayPlacement, MountKind, ThermalClass
    from tests.support.method_issues import TRACKING_ARRAYS

    arrays: tuple[CapacityArray, ...]
    if use_roof:
        arrays = (
            CapacityArray(
                dc_share=Decimal("0.500000"),
                placement=ArrayPlacement.ROOF,
                mount=MountKind.FIXED,
                tilt=10.0,
                azimuth=90.0,
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.SEMI_INTEGRATED,
            ),
            CapacityArray(
                dc_share=Decimal("0.500000"),
                placement=ArrayPlacement.ROOF,
                mount=MountKind.FIXED,
                tilt=10.0,
                azimuth=270.0,
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.SEMI_INTEGRATED,
            ),
        )
    else:
        arrays = TRACKING_ARRAYS

    replay.capacity(
        (Row(1, HISTORY_FROM, export_limit_mw, dc_mw, arrays=arrays),),
        LIVE_SLOT - 3 * DAY,
    )

    def diurnal(
        first_hour: datetime, count: int, *, transmittance: float = 1.0
    ) -> tuple[list[float], list[float], list[float]]:
        ghi, dni, dhi = [], [], []
        for offset in range(count):
            local_hour_mid = ((first_hour + offset * HOUR).hour + 3) % 24 + 0.5
            light = transmittance * max(0.0, cos((local_hour_mid - 12.0) * pi / 12.0))
            ghi.append(650.0 * light)
            dni.append(725.0 * light)
            dhi.append(120.0 * light)
        return ghi, dni, dhi

    history_days = 80
    first_hist = LIVE_SLOT.date() - history_days * DAY
    hist_runs: list[HostedRun] = []
    for offset in range(history_days):
        day_start = datetime.combine(first_hist + offset * DAY, datetime.min.time(), UTC)
        ghi, dni, dhi = diurnal(day_start, 24)
        for member in Member:
            hist_runs.append(
                HostedRun(
                    model=member.value,
                    kind="fixed_24h",
                    first_hour=day_start,
                    hour_count=24,
                    latitude=39,
                    longitude=35,
                    mode="paid",
                    cell_latitude=39,
                    cell_longitude=35,
                    elevation_m=1000,
                    ghi=ghi,
                    dni=dni,
                    dhi=dhi,
                    temperature_2m=[20.0] * 24,
                    wind_speed_10m=[1.0] * 24,
                    request={},
                    fetched_at=day_start + 2 * DAY,
                    sha256=sha256(f"{member.value}-{offset}".encode()).hexdigest(),
                )
            )
    for member in Member:
        run_time = gate_run(member, LIVE_SLOT)
        # Keep winter irradiance within the range of the fitted correction.
        ghi, dni, dhi = diurnal(run_time, 72, transmittance=0.35)
        hist_runs.append(
            HostedRun(
                model=member.value,
                kind="single_run",
                run_time=run_time,
                first_hour=run_time,
                hour_count=72,
                latitude=39,
                longitude=35,
                mode="paid",
                cell_latitude=39,
                cell_longitude=35,
                elevation_m=1000,
                ghi=ghi,
                dni=dni,
                dhi=dhi,
                temperature_2m=[20.0] * 72,
                wind_speed_10m=[1.0] * 72,
                request={},
                fetched_at=LIVE_SLOT - HOUR,
                sha256=sha256(f"gate-{member.value}".encode()).hexdigest(),
            )
        )
    seed_hosted_runs(hist_runs)

    replay.at(LIVE_SLOT - 2 * DAY)
    scale = dc_mw / 16.0
    observations: list[ProductionObservation] = []
    for offset in range(history_days):
        day = first_hist + offset * DAY
        for local_idx in range(24):
            start = local_hour(day, local_idx)
            light = max(0.0, cos((local_idx + 0.5 - 12.0) * pi / 12.0))
            if light > 0.35:
                energy = 8.0 * scale * light
            elif light > 0.05:
                energy = 0.0
            elif light > 0.0:
                energy = 2.0 * scale
            else:
                energy = 0.0
            observations.append(
                ProductionObservation(
                    plant=replay.plant,
                    configuration=replay.configuration,
                    measurement_basis=replay.configuration.measurement_basis,
                    starts_at=start,
                    ends_at=start + HOUR,
                    energy_mwh=energy,
                    quality="valid",
                    source="Plant meter",
                    recorded_by=replay.system.member,
                )
            )
    ProductionObservation.objects.bulk_create(observations)

    accept_any_record(replay.monkeypatch)
    if record_version is not None:
        with replay.monkeypatch.context() as recording:
            issue_only_by(recording, record_version)
            replay.morning()
    else:
        replay.morning()
    stored = replay.issue_on(FIRST)
    assert stored.status == "issued"
    if record_version is not None:
        assert stored.version == record_version
    replay.meters(FIRST, value="4")
    replay.meters(FIRST, kind="realtime_generation", value="4")
    replay.at(READ_AT)


def test_records_only_replay_preserves_recorded_reserve_on_fourteen_mw_roof(
    replay: ReplayPlant,
) -> None:
    _seed_real_history_for_replay(
        replay, export_limit_mw=14.0, dc_mw=16.0, use_roof=True, record_version="open-blend-v6"
    )

    document = replay.replay_json(
        FIRST, FIRST, "--records-known-at", (LIVE_SLOT + HOUR).isoformat()
    )

    assert document["replay_check"] == {"recorded": 1, "equal": 1, "mismatches": []}
    assert document["arms"]["a"]["version"] == "open-blend-v6"
    assert document["arms"]["b"]["version"] == "open-blend-v6"
    (day,) = document["days"]
    assert day["a"]["status"] == day["b"]["status"] == "issued"
    assert day["b"]["score"] == day["a"]["score"]
    assert day["pairs"]["settlement_all_hours"]["error_change_mwh"] == 0.0


def test_replay_accepts_current_on_recorded_reserve_roof_span(replay: ReplayPlant) -> None:
    _seed_real_history_for_replay(
        replay, export_limit_mw=14.0, dc_mw=16.0, use_roof=True, record_version="open-blend-v6"
    )

    document = replay.replay_json(FIRST, FIRST, "--candidate", "open-blend-v7")

    assert document["replay_check"] == {"recorded": 1, "equal": 1, "mismatches": []}
    assert document["arms"]["a"]["version"] == "open-blend-v6"
    assert document["arms"]["b"]["version"] == "open-blend-v7"
    (day,) = document["days"]
    assert day["a"]["status"] == day["b"]["status"] == "issued"
    assert (
        day["b"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"]
        == day["a"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"]
    )


def test_replay_accepts_current_on_recorded_reserve_tracker_span(replay: ReplayPlant) -> None:
    _seed_real_history_for_replay(
        replay, export_limit_mw=99.85, dc_mw=130.48, use_roof=False, record_version="open-blend-v6"
    )

    document = replay.replay_json(FIRST, FIRST, "--candidate", "open-blend-v7")

    assert document["replay_check"] == {"recorded": 1, "equal": 1, "mismatches": []}
    assert document["arms"]["a"]["version"] == "open-blend-v6"
    assert document["arms"]["b"]["version"] == "open-blend-v7"
    (day,) = document["days"]
    assert day["a"]["status"] == day["b"]["status"] == "issued"
    assert day["b"]["score"] == day["a"]["score"]


def test_replay_scores_the_correction_and_refuses_a_damaged_fit(replay: ReplayPlant) -> None:
    from pyracast.forecast_method.contract import Site
    from pyracast.method_forecasts.inputs import Prepared
    from pyracast.shared_correction import centre_version
    from pyracast.shared_correction.centre_version import centre_trees
    from tests.support.centre_weather import centre_weather

    _seed_real_history_for_replay(
        replay, export_limit_mw=99.85, dc_mw=130.48, use_roof=False, record_version="open-blend-v6"
    )
    weather = centre_weather(Site(39, 35, 1000), (FIRST - n * DAY for n in range(75, -1, -1)))
    replay.monkeypatch.setattr(Prepared, "centre", lambda _prepared, _day, _version: weather)
    options = (FIRST, FIRST, "--candidate", "open-blend-v7")

    document = replay.replay_json(*options)

    assert document["replay_check"] == {"recorded": 1, "equal": 1, "mismatches": []}
    (day,) = document["days"]
    assert day["a"]["status"] == day["b"]["status"] == "issued"
    assert day["a"]["uncorrected_hours"] is None
    assert day["b"]["uncorrected_hours"] == 0
    assert (
        day["b"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"]
        != day["a"]["score"]["variants"]["settlement_all_hours"]["forecast_mwh"]
    )

    replay.monkeypatch.setattr(
        centre_version,
        "centre_trees",
        lambda fit: centre_trees(replace(fit, trees_sha256="0" * 64)),
    )
    (refused,) = replay.replay_json(*options)["days"]
    assert refused["b"]["status"] == "method_error"
    assert refused["b"]["error"] == "DamagedCorrectionFileError"
    assert refused["b"]["score"] is None
    assert refused["b"]["uncorrected_hours"] is None


def test_replay_tells_the_reserve_the_inverter_ac_left_by_the_pinned_outages(
    replay: ReplayPlant,
) -> None:

    from pyracast.forecast_method.contract import MethodOutput
    from pyracast.shared_correction.base_record import BaseRecord, InverterAcInService
    from tests.support.forecast_replay import hourly_method, use_reserve
    from tests.support.method_issues import TRACKING_ARRAYS

    replay.capacity(
        (Row(1, HISTORY_FROM, 10, 16, 4, 12, arrays=TRACKING_ARRAYS),), LIVE_SLOT - 3 * DAY
    )
    replay.outage(
        local_hour(HISTORY_DAYS[0], 0),
        local_hour(HISTORY_DAYS[1], 0),
        recorded_at=LIVE_SLOT - HOUR,
        effect="stations_out",
        stations_out=[1, 2],
    )
    recorded_morning(replay)
    replay.outage(
        local_hour(FIRST, 0), None, recorded_at=READ_AT, effect="stations_out", stations_out=[3]
    )
    told: list[object] = []

    def reserve_forecast(record: BaseRecord, days: Sequence[date]) -> MethodOutput:
        told.append(record.inverter_ac)
        return hourly_method("open-blend-v6", None)(replace(record.inputs, target_days=tuple(days)))

    use_reserve(replay.monkeypatch, reserve_forecast)

    document = replay.replay_json(FIRST, FIRST, "--candidate", "open-blend-v6")

    assert document["days"][0]["b"]["status"] == "issued"
    assert told == [
        (
            InverterAcInService(local_hour(HISTORY_FROM, 0), None),
            InverterAcInService(local_hour(HISTORY_DAYS[0], 0), 6),
            InverterAcInService(local_hour(HISTORY_DAYS[1], 0), None),
        )
    ]


@pytest.mark.parametrize(("level", "status"), [(1.3, "issued"), (1.55, "facts_incomplete")])
def test_replay_refuses_a_reserve_day_above_the_declared_power(
    replay: ReplayPlant, level: float, status: str
) -> None:

    from pyracast.forecast_method.contract import MethodOutput
    from pyracast.shared_correction.base_record import BaseRecord
    from pyracast.shared_correction.version import BaseDiagnostics
    from tests.support.forecast_replay import hourly_method, use_reserve

    def at_level(days: tuple[DayForecast, ...]) -> tuple[DayForecast, ...]:
        return tuple(
            replace(
                day,
                diagnostics=BaseDiagnostics(
                    **vars(day.diagnostics) | {"levels": dict.fromkeys(day.members_used, level)}
                ),
            )
            for day in days
        )

    def reserve_forecast(record: BaseRecord, days: Sequence[date]) -> MethodOutput:
        return hourly_method("open-blend-v6", None, reshape=at_level)(
            replace(record.inputs, target_days=tuple(days))
        )

    recorded_morning(replay)
    use_reserve(replay.monkeypatch, reserve_forecast)
    replay.at(READ_AT)

    document = replay.replay_json(FIRST, FIRST, "--candidate", "open-blend-v6")

    assert document["days"][0]["b"]["status"] == status


def test_replay_refuses_current_on_current_only_and_stand_in_only_spans(
    replay: ReplayPlant,
) -> None:
    two_arms = "Give --candidate or --records-known-at: the replay compares two arms."
    replay.at(READ_AT)
    assert refusal(replay, FIRST, FIRST, "--candidate", "open-blend-v7") == two_arms

    _seed_real_history_for_replay(
        replay, export_limit_mw=14.0, dc_mw=16.0, use_roof=True, record_version=None
    )
    assert replay.issue_on(FIRST).version == "open-blend-v7"
    assert refusal(replay, FIRST, FIRST, "--candidate", "open-blend-v7") == two_arms


def test_replay_keeps_recorded_earlier_basis_issue_with_empty_meters_after_basis_switch(
    replay: ReplayPlant,
) -> None:
    from pyracast.accounts.authorization import Member as WorkspaceMember
    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from tests.support.domain import declared_start

    recorded_morning(replay)
    revise_plant(
        WorkspaceMember(replay.system.member),
        replay.system.tenant.pk,
        replay.system.region.pk,
        replay.plant.pk,
        PlantParameters(
            name=replay.plant.name,
            production_start=declared_start(replay.plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    replay.plant.refresh_from_db()

    document = replay.replay_json(FIRST, FIRST, "--candidate", CANDIDATE)
    assert document["replay_check"] == {"recorded": 1, "equal": 1, "mismatches": []}
    (day,) = document["days"]
    assert day["inputs"]["kind"] == "recorded"
    assert day["a"]["score"]["variants"]["settlement_all_hours"]["meter_mwh"] is None
    assert "meter" in day["a"]["score"]["variants"]["settlement_all_hours"]["missing"]
    assert day["a"]["score"]["variants"]["provisional_all_hours"]["meter_mwh"] is None
    assert "meter" in day["a"]["score"]["variants"]["provisional_all_hours"]["missing"]


def test_an_issued_partial_meter_selection_replays_after_the_full_day_arrives(
    replay: ReplayPlant,
) -> None:
    from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.provisional_measurements import acquisition

    replay.register()
    day = HISTORY_DAYS[0]
    source = (replay.configuration, replay.connection)
    partial = acquisition(source, day=day, values=["0", "5"])
    replay.morning()
    issue = replay.issue_on(FIRST)
    assert (
        issue.inputs["measurement_selection_policy"]
        == "manual-over-settlement-over-provisional-hour-v4"
    )
    assert issue.inputs["meter_snapshot_ids"] == [partial.pk]
    full = acquisition(source, day=day, minute=1, complete=True)
    replay.at(READ_AT)
    prepared = recorded_call(issue).prepare()
    assert prepared.manifest["meter_sha256"] == issue.inputs["meter_sha256"]
    assert prepared.manifest["meter_snapshot_ids"] == [partial.pk]
    assert recorded_inputs_match(issue, prepared)
    assert replay.replay_json(FIRST, FIRST, "--candidate", CANDIDATE)["replay_check"] == {
        "recorded": 1,
        "equal": 1,
        "mismatches": [],
    }
    start = local_hour(day, 0)
    rows, _ = select_plant_meter(replay.plant, start, start + DAY, LIVE_SLOT)
    assert len(rows) == 24
    assert all(r.snapshot == full for r in rows)


@pytest.mark.parametrize("state", ["whole", "open", "three hours", "several"])
def test_target_outages_keep_the_issued_figures_and_replay_pins(
    replay: ReplayPlant, state: str
) -> None:
    if state in ("open", "several"):
        replay.outage(
            local_hour(FIRST - DAY, 0),
            None,
            recorded_at=LIVE_SLOT - HOUR,
            effect="reduced_capacity",
            panels_mw=12,
        )
    if state in ("three hours", "several"):
        replay.outage(local_hour(FIRST, 10), local_hour(FIRST, 13), recorded_at=LIVE_SLOT - HOUR)
    _seed_real_history_for_replay(
        replay, export_limit_mw=14.0, dc_mw=16.0, use_roof=True, record_version=None
    )
    row = replay.issue_on(FIRST)
    assert row.version == VERSION
    assert row.inputs["calculation"] == {"corrected": False}
    assert set(row.inputs["target_runs"]) == set(Member)
    pins = list(
        IncidentRevision.objects.filter(incident__plant=replay.plant)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    assert row.inputs["incident_revision_ids"] == pins
    assert row.diagnostics["method"]["analog_history_hours"] == 823
    partial = state in ("open", "several")
    stopped = state in ("three hours", "several")
    assert len(pins) == int(partial) + int(stopped)
    assert row.steps is not None
    assert row.steps[12]["power_mw"] == pytest.approx(
        2.2221766057671077 if partial else 2.9629021410228105, abs=1e-12
    )
    assert row.payloads is not None
    assert row.outage_scenarios is not None
    for interval, count in (("60", 24), ("15", 96)):
        payload = row.payloads[interval]
        assert len(payload["intervals"]) == count
        assert payload["energy_mwh"] == pytest.approx(
            15.752197864555173 if partial else 21.002930486073566, abs=1e-11
        )
        scenario = row.outage_scenarios[interval]
        if stopped:
            assert scenario["status"] == "planned"
            for index, step in enumerate(scenario["result"]["intervals"]):
                power = payload["intervals"][index]["mean_power_mw"]
                assert step["mean_power_mw"] == (0 if 10 <= index * 24 // count < 13 else power)
        else:
            assert scenario is None
    document = replay.replay_json(
        FIRST, FIRST, "--records-known-at", (LIVE_SLOT + HOUR).isoformat()
    )
    assert document["replay_check"] == {"recorded": 1, "equal": 1, "mismatches": []}
