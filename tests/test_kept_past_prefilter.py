from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from itertools import combinations
from typing import Any, cast

import pytest
from django.db import connections

from pyracast.forecast_method.contract import (
    DayForecast,
    Member,
    MemberRun,
    MethodInput,
    PlantFacts,
)
from pyracast.method_forecasts import kept_past, past_codec, past_preparation, past_schedule
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import PreparedCall
from pyracast.method_forecasts.models import KeptPast
from pyracast.method_forecasts.past_build import BUILD
from pyracast.method_forecasts.past_codec import KeptWeather, StoredPast
from pyracast.method_forecasts.past_inputs import Fingerprint, PastInputs
from pyracast.shared_correction.base_record import (
    BaseRecord,
    InverterAcInService,
    PanelDcInService,
)
from pyracast.shared_correction.centre_base import (
    ENSEMBLE,
    MET_OFFICE,
    WEATHERNEXT,
    CentreModel,
)
from pyracast.shared_correction.centre_light import CentreWeather
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V7,
    DayMembers,
    DayPast,
    NotLearntError,
    WithheldError,
    centre_forecast,
    past_maker,
    prepare_day_past,
)
from pyracast.shared_correction.old_readings import OldReadings, at_age, last_reading
from tests.support.last_days import CENTRE_CASES, TOMORROW, without_readings_since
from tests.support.shared_correction import DAY, invented_plant, without_runs

_TENANT = 7
_PLANT = 42
_INPUTS_DIGEST = b"i" * 32
_SELECTION_DIGEST = b"s" * 32
_HISTORY_SHA = "a" * 64
_SELECTION_KEY = "selection-digest"
_BASE_TIME = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)


@dataclass(frozen=True)
class _StubSelection:
    key: str = _SELECTION_KEY

    def digest(self, zone: str, *, up_to: date | None = None) -> str:
        del zone, up_to
        return self.key


@dataclass(frozen=True)
class _StubPrepared:
    plant: PlantFacts
    slot_at: datetime
    runs: tuple[MemberRun, ...]
    centre: CentreWeather
    first_weather_day: date | None
    inverter_ac: tuple[InverterAcInService, ...] = ()
    panel_dc: tuple[PanelDcInService, ...] = ()
    recorded: Calculation | None = None
    read_through: date | None = None
    weather_selection: _StubSelection = _StubSelection()

    def plant_for(self, day: date) -> tuple[PlantFacts, tuple[InverterAcInService, ...]]:
        del day
        return self.plant, self.inverter_ac

    def panel_dc_for(self, day: date) -> tuple[PanelDcInService, ...]:
        del day
        return self.panel_dc

    def centre_on(self, day: date, version: str, dates: set[date]) -> CentreWeather:
        del day, version
        return CentreWeather(
            {d: v for d, v in self.centre.ensemble.items() if d in dates},
            {d: v for d, v in self.centre.met_office.items() if d in dates},
            {d: v for d, v in self.centre.clouds.items() if d in dates},
            {d: v for d, v in self.centre.weathernext.items() if d in dates},
        )


class _MemoryKeptPastQuery:
    """In-memory stand-in for `QuerySet[KeptPast]` recording filter predicates."""

    def __init__(
        self,
        rows: list[KeptPast],
        filter_log: list[dict[str, Any]] | None = None,
    ) -> None:
        self._rows = list(rows)
        self.filter_log: list[dict[str, Any]] = [] if filter_log is None else filter_log

    def filter(self, **kwargs: Any) -> _MemoryKeptPastQuery:
        self.filter_log.append(dict(kwargs))
        matched = [row for row in self._rows if _row_matches(row, kwargs)]
        return _MemoryKeptPastQuery(matched, self.filter_log)

    def order_by(self, *fields: str) -> _MemoryKeptPastQuery:
        ordered = list(self._rows)
        for field_name in reversed(fields):
            reverse = field_name.startswith("-")
            attr = field_name.removeprefix("-")
            ordered.sort(key=lambda row: getattr(row, attr), reverse=reverse)
        return _MemoryKeptPastQuery(ordered, self.filter_log)

    def values_list(self, *fields: str) -> list[tuple[Any, ...]]:
        return [tuple(getattr(row, name) for name in fields) for row in self._rows]

    def first(self) -> KeptPast | None:
        return self._rows[0] if self._rows else None

    def exists(self) -> bool:
        return bool(self._rows)

    def __iter__(self) -> Iterator[KeptPast]:
        return iter(self._rows)


def _row_matches(row: KeptPast, predicates: dict[str, Any]) -> bool:
    for key, expected in predicates.items():
        if key.endswith("__isnull"):
            value = getattr(row, key.removesuffix("__isnull"))
            if (value is None) is not bool(expected):
                return False
        elif key.endswith("__in"):
            value = getattr(row, key.removesuffix("__in"))
            if bytes(value) not in {bytes(item) for item in expected}:
                return False
        else:
            if getattr(row, key) != expected:
                return False
    return True


@contextmanager
def _noop_storage() -> Iterator[None]:
    yield


def _kept_weather(first_day: date | None) -> KeptWeather:
    return KeptWeather(first_day, ((_SELECTION_KEY, _HISTORY_SHA),))


def _make_row(
    past: DayPast,
    *,
    last_read: date | None,
    first_weather_day: date | None,
    prepared_at: datetime,
    build: bytes = BUILD,
    inputs_digest: bytes = _INPUTS_DIGEST,
    selection_digest: bytes = _SELECTION_DIGEST,
    members: bytes | None = None,
    body: bytes | None = None,
) -> KeptPast:
    row = KeptPast(
        plant_id=_PLANT,
        target_date=past.day,
        members=kept_past.members_key(past.members) if members is None else members,
        prepared_at=prepared_at,
        last_read=last_read,
        build=build,
        inputs=inputs_digest,
        selection=selection_digest,
    )
    if body is None:
        row.body = past_codec.encode(
            StoredPast(past, _kept_weather(first_weather_day)),
            kept_past._key(row, _TENANT),
        )
    else:
        row.body = body
    return row


def _candidate(
    day: date,
    rows: list[KeptPast],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[kept_past.Candidate, _MemoryKeptPastQuery]:
    query = _MemoryKeptPastQuery(rows)
    candidate = kept_past.Candidate(
        source=cast(PastInputs, type("_Source", (), {"day": day})()),
        fingerprint=Fingerprint(_INPUTS_DIGEST, _INPUTS_DIGEST),
        selection=_SELECTION_DIGEST,
        tenant=_TENANT,
    )
    monkeypatch.setattr(kept_past, "storage", _noop_storage)
    monkeypatch.setattr(candidate, "rows", lambda: query)
    return candidate, query


def _prepared_from(
    inputs: MethodInput,
    centre: CentreWeather,
    *,
    inverter_ac: tuple[InverterAcInService, ...] = (),
    panel_dc: tuple[PanelDcInService, ...] = (),
    recorded: Calculation | None = None,
) -> PreparedCall:
    first_day = min((run.day for run in inputs.history), default=None)
    return cast(
        PreparedCall,
        _StubPrepared(
            plant=inputs.plant,
            slot_at=inputs.slot_at,
            runs=inputs.runs,
            centre=centre,
            first_weather_day=first_day,
            inverter_ac=inverter_ac,
            panel_dc=panel_dc,
            recorded=recorded,
        ),
    )


def _unfiltered_applied(
    candidate: kept_past.Candidate,
    rows: list[KeptPast],
    prepared: PreparedCall,
) -> tuple[tuple[Calculation, DayForecast] | None, str]:
    """Reference behavior without the `members__in` SQL pre-filter (preserving NotLearntError)."""
    matching = sorted(
        (
            row
            for row in rows
            if row.prepared_at is not None
            and row.build == BUILD
            and row.inputs == candidate.fingerprint.past
            and row.selection == candidate.selection
        ),
        key=lambda row: cast(datetime, row.prepared_at),
    )
    if not matching:
        prepared_rows = sorted(
            (row for row in rows if row.prepared_at is not None),
            key=lambda row: cast(datetime, row.prepared_at),
            reverse=True,
        )
        if not prepared_rows:
            return None, "missing"
        newest = prepared_rows[0]
        if newest.build != BUILD:
            return None, "build"
        if newest.inputs != candidate.fingerprint.past:
            return None, "inputs"
        return None, "selection"
    reason = "missing"
    for row in matching:
        try:
            return candidate._apply(row, prepared), "ready"
        except NotLearntError as error:
            return None, str(error)
        except (WithheldError, past_codec.DamagedPastError) as error:
            reason = str(error)
    return None, reason


def test_ifs_history_present_and_absent_both_match_prefilter_with_bit_equality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = CENTRE_CASES["tracker"]()
    day = case.day
    with_ifs_inputs = case.plant.inputs
    without_ifs_inputs = without_runs(
        with_ifs_inputs,
        lambda run: run.member is Member.IFS025 and run.day < day,
    )
    assert with_ifs_inputs.runs == without_ifs_inputs.runs

    with_ifs_record = BaseRecord(with_ifs_inputs)
    without_ifs_record = BaseRecord(without_ifs_inputs)
    with_ifs_kept: dict[date, DayPast] = {}
    without_ifs_kept: dict[date, DayPast] = {}
    full_with_ifs = centre_forecast(
        OPEN_BLEND_V7, with_ifs_record, case.centre, day, keep=with_ifs_kept
    )
    full_without_ifs = centre_forecast(
        OPEN_BLEND_V7, without_ifs_record, case.centre, day, keep=without_ifs_kept
    )
    assert full_with_ifs.status == "issued"
    assert full_without_ifs.status == "issued"

    past_with_ifs = with_ifs_kept[day]
    past_without_ifs = without_ifs_kept[day]
    key_with_ifs = kept_past.members_key(past_with_ifs.members)
    key_without_ifs = kept_past.members_key(past_without_ifs.members)
    assert past_with_ifs.members.ordinary == past_without_ifs.members.ordinary
    assert past_with_ifs.members.with_centres == (
        Member.ICON_GLOBAL,
        Member.IFS025,
        Member.AIFS025,
        ENSEMBLE,
        MET_OFFICE,
        WEATHERNEXT,
    )
    assert past_without_ifs.members.with_centres == (
        Member.ICON_GLOBAL,
        Member.IFS025,
        Member.AIFS025,
        MET_OFFICE,
    )
    assert key_with_ifs != key_without_ifs

    prepared_with_ifs = _prepared_from(with_ifs_inputs, case.centre)
    prepared_without_ifs = _prepared_from(without_ifs_inputs, case.centre)
    allowed = kept_past.candidate_members_keys(prepared_with_ifs, day)
    assert len(allowed) == 8
    assert key_with_ifs in allowed
    assert key_without_ifs in allowed

    for prepared_call, past, full in (
        (prepared_with_ifs, past_with_ifs, full_with_ifs),
        (prepared_without_ifs, past_without_ifs, full_without_ifs),
    ):
        row = _make_row(
            past,
            last_read=None,
            first_weather_day=prepared_call.first_weather_day,
            prepared_at=_BASE_TIME,
        )
        candidate, _ = _candidate(day, [row], monkeypatch)
        applied = candidate.applied(prepared_call)
        assert applied is not None
        assert candidate.reason == "ready"
        assert kept_past.first_difference(full, applied[1]) == ""


def test_met_office_gfs_substitution_and_all_ordinary_subsets() -> None:
    case = CENTRE_CASES["tracker"]()
    day = case.day
    runs_by_member = {run.member: run for run in case.plant.inputs.runs if run.day == day}
    other_day_run = replace(runs_by_member[Member.GFS], day=day + DAY)
    centre_models = tuple(cast(Member, model) for model in CentreModel)

    empty_prepared = _prepared_from(replace(case.plant.inputs, runs=(other_day_run,)), case.centre)
    assert kept_past.candidate_members_keys(empty_prepared, day) == ()

    all_non_empty_keys: set[bytes] = set()
    for size in range(1, len(Member) + 1):
        for subset in combinations(Member, size):
            # Pass runs in reversed order with another day's run mixed in to prove canonicalization.
            shuffled_runs = (*(runs_by_member[m] for m in reversed(subset)), other_day_run)
            prepared_call = _prepared_from(
                replace(case.plant.inputs, runs=shuffled_runs), case.centre
            )
            allowed = kept_past.candidate_members_keys(prepared_call, day)
            assert len(allowed) == 8
            assert len(set(allowed)) == 8

            expected: set[bytes] = set()
            for centre_count in range(len(centre_models) + 1):
                for centres in combinations(centre_models, centre_count):
                    ordinary_kept: tuple[Member, ...]
                    if MET_OFFICE in centres:
                        ordinary_kept = tuple(m for m in subset if m is not Member.GFS)
                        assert Member.GFS not in ordinary_kept
                    else:
                        ordinary_kept = subset
                    expected.add(
                        kept_past.members_key(DayMembers(subset, (*ordinary_kept, *centres)))
                    )
            assert set(allowed) == expected
            all_non_empty_keys.update(allowed)

    assert len(all_non_empty_keys) == 15 * 8


def test_non_matching_ordinary_rows_filtered_in_sql_before_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = CENTRE_CASES["tracker"]()
    day = case.day
    record = BaseRecord(case.plant.inputs)
    make = past_maker(OPEN_BLEND_V7, record, case.centre, day)
    matching_past = make(past_schedule.WITH_CENTRES)
    without_icon = DayMembers(
        tuple(m for m in Member if m is not Member.ICON_GLOBAL),
        (Member.IFS025, Member.AIFS025, ENSEMBLE, MET_OFFICE, WEATHERNEXT),
    )
    non_matching_past = make(without_icon)
    prepared_call = _prepared_from(case.plant.inputs, case.centre)
    allowed = kept_past.candidate_members_keys(prepared_call, day)

    # Confirm Django compiles `members__in=allowed` into an indexed SQL `IN` predicate.
    qs = KeptPast.objects.filter(
        plant_id=_PLANT,
        target_date=day,
        prepared_at__isnull=False,
        build=BUILD,
        inputs=_INPUTS_DIGEST,
        selection=_SELECTION_DIGEST,
        members__in=allowed,
    ).order_by("prepared_at")
    sql, params = qs.query.sql_with_params()
    assert '"method_forecasts_keptpast"."members" IN (' in sql
    assert len(allowed) == 8
    binary_params = {bytes(param.obj) for param in params if hasattr(param, "obj")}
    assert set(allowed) <= binary_params
    assert connections["default"].vendor == "postgresql"

    non_matching_row = _make_row(
        non_matching_past,
        last_read=None,
        first_weather_day=prepared_call.first_weather_day,
        prepared_at=_BASE_TIME,
    )
    matching_row = _make_row(
        matching_past,
        last_read=None,
        first_weather_day=prepared_call.first_weather_day,
        prepared_at=_BASE_TIME + timedelta(minutes=1),
    )

    decoded_keys: list[bytes] = []
    real_decode = past_codec.decode

    def spy_decode(body: bytes, key: bytes) -> StoredPast:
        decoded_keys.append(key)
        return real_decode(body, key)

    monkeypatch.setattr(past_codec, "decode", spy_decode)

    # Non-matching ordinary-member row is earlier, yet filtered out before decode.
    candidate, query = _candidate(day, [non_matching_row, matching_row], monkeypatch)
    applied = candidate.applied(prepared_call)
    assert applied is not None
    assert candidate.used is matching_row
    assert any("members__in" in call for call in query.filter_log)
    assert decoded_keys == [kept_past._key(matching_row, _TENANT)]

    # When ONLY non-matching ordinary-member rows exist, zero rows are decoded and reason is exact.
    decoded_keys.clear()
    only_wrong_ordinary, _ = _candidate(day, [non_matching_row], monkeypatch)
    assert only_wrong_ordinary.applied(prepared_call) is None
    assert decoded_keys == []
    assert only_wrong_ordinary.reason == "different_weather_models"

    # Empty target runs with matching build/inputs/selection row reports `no_target_weather`.
    no_runs_prepared = _prepared_from(replace(case.plant.inputs, runs=()), case.centre)
    no_runs_candidate, _ = _candidate(day, [matching_row], monkeypatch)
    assert no_runs_candidate.applied(no_runs_prepared) is None
    assert decoded_keys == []
    assert no_runs_candidate.reason == "no_target_weather"

    # Non-member failure reasons remain intact when no row matches build/inputs/selection.
    empty_cand, _ = _candidate(day, [], monkeypatch)
    assert empty_cand.applied(prepared_call) is None
    assert empty_cand.reason == "missing"

    wrong_build = _make_row(
        matching_past,
        last_read=None,
        first_weather_day=prepared_call.first_weather_day,
        prepared_at=_BASE_TIME,
        build=b"x" * 32,
    )
    build_cand, _ = _candidate(day, [wrong_build], monkeypatch)
    assert build_cand.applied(prepared_call) is None
    assert build_cand.reason == "build"

    wrong_inputs = _make_row(
        matching_past,
        last_read=None,
        first_weather_day=prepared_call.first_weather_day,
        prepared_at=_BASE_TIME,
        inputs_digest=b"y" * 32,
    )
    inputs_cand, _ = _candidate(day, [wrong_inputs], monkeypatch)
    assert inputs_cand.applied(prepared_call) is None
    assert inputs_cand.reason == "inputs"

    wrong_selection = _make_row(
        matching_past,
        last_read=None,
        first_weather_day=prepared_call.first_weather_day,
        prepared_at=_BASE_TIME,
        selection_digest=b"z" * 32,
    )
    selection_cand, _ = _candidate(day, [wrong_selection], monkeypatch)
    assert selection_cand.applied(prepared_call) is None
    assert selection_cand.reason == "selection"


def test_not_learnt_error_stops_loop_while_damaged_row_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = CENTRE_CASES["tracker"]()
    day = case.day
    record = BaseRecord(case.plant.inputs)
    make = past_maker(OPEN_BLEND_V7, record, case.centre, day)
    matching_past = make(past_schedule.WITH_CENTRES)
    other_centre_past = make(past_preparation._WITHOUT_MET_OFFICE)

    # Lower target-day inverter AC export limit so DC/AC ratio is genuinely outside what was learnt.
    (facts,) = case.plant.inputs.plant.facts_by_date
    low_ac_plant = replace(
        case.plant.inputs.plant,
        facts_by_date=(facts, replace(facts, first_day=day, export_limit_mw=10.0)),
    )
    dcac_prepared = _prepared_from(replace(case.plant.inputs, plant=low_ac_plant), case.centre)

    matching_row = _make_row(
        matching_past,
        last_read=None,
        first_weather_day=dcac_prepared.first_weather_day,
        prepared_at=_BASE_TIME,
    )
    mismatched_centre_row = _make_row(
        other_centre_past,
        last_read=None,
        first_weather_day=dcac_prepared.first_weather_day,
        prepared_at=_BASE_TIME + timedelta(minutes=1),
    )

    decoded: list[bytes] = []
    real_decode = past_codec.decode

    def spy_decode(body: bytes, key: bytes) -> StoredPast:
        decoded.append(key)
        return real_decode(body, key)

    monkeypatch.setattr(past_codec, "decode", spy_decode)

    candidate, _ = _candidate(day, [matching_row, mismatched_centre_row], monkeypatch)
    assert candidate.applied(dcac_prepared) is None
    assert candidate.reason == "outside_what_was_learnt:dcac"
    assert decoded == [kept_past._key(matching_row, _TENANT)]

    # Corrupt row first (matching ordinary members) must NOT hide a valid matching row after it.
    decoded.clear()
    normal_prepared = _prepared_from(case.plant.inputs, case.centre)
    damaged_row = _make_row(
        other_centre_past,
        last_read=None,
        first_weather_day=normal_prepared.first_weather_day,
        prepared_at=_BASE_TIME,
        body=b"corrupt",
    )
    valid_row = _make_row(
        matching_past,
        last_read=None,
        first_weather_day=normal_prepared.first_weather_day,
        prepared_at=_BASE_TIME + timedelta(minutes=1),
    )
    resilient, _ = _candidate(day, [damaged_row, valid_row], monkeypatch)
    result = resilient.applied(normal_prepared)
    assert result is not None
    assert resilient.used is valid_row
    full = centre_forecast(OPEN_BLEND_V7, record, case.centre, day)
    assert kept_past.first_difference(full, result[1]) == ""


def test_filtered_applied_matches_unfiltered_across_synthetic_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Missing GFS + Met Office simultaneously:
    #    - With only standard `_TOMORROW` variants -> both return None (`different_weather_models`).
    #    - With the actual `(ICON, IFS, AIFS)` + `(ENSEMBLE, WEATHERNEXT)` row -> bit-identical hit.
    tracker = CENTRE_CASES["tracker"]()
    day = tracker.day
    no_gfs_inputs = without_runs(
        tracker.plant.inputs,
        lambda run: run.member is Member.GFS and run.day == day,
    )
    no_met_office_centre = replace(
        tracker.centre,
        met_office={d: v for d, v in tracker.centre.met_office.items() if d != day},
    )
    no_gfs_record = BaseRecord(no_gfs_inputs)
    no_gfs_prepared = _prepared_from(no_gfs_inputs, no_met_office_centre)
    full_no_gfs_met = centre_forecast(OPEN_BLEND_V7, no_gfs_record, no_met_office_centre, day)
    assert full_no_gfs_met.status == "issued"

    full_make = past_maker(OPEN_BLEND_V7, BaseRecord(tracker.plant.inputs), tracker.centre, day)
    tomorrow_rows = [
        _make_row(
            full_make(members),
            last_read=None,
            first_weather_day=no_gfs_prepared.first_weather_day,
            prepared_at=_BASE_TIME + timedelta(minutes=idx),
        )
        for idx, members in enumerate(past_preparation._TOMORROW)
    ]
    miss_filtered, _ = _candidate(day, tomorrow_rows, monkeypatch)
    miss_unfiltered, _ = _candidate(day, tomorrow_rows, monkeypatch)
    assert miss_filtered.applied(no_gfs_prepared) is None
    unfiltered_res, unfiltered_reason = _unfiltered_applied(
        miss_unfiltered, tomorrow_rows, no_gfs_prepared
    )
    assert unfiltered_res is None
    assert miss_filtered.reason == unfiltered_reason == "different_weather_models"

    exact_members = DayMembers(
        (Member.ICON_GLOBAL, Member.IFS025, Member.AIFS025),
        (Member.ICON_GLOBAL, Member.IFS025, Member.AIFS025, ENSEMBLE, WEATHERNEXT),
    )
    exact_past = prepare_day_past(
        OPEN_BLEND_V7, no_gfs_record, no_met_office_centre, day, exact_members
    )
    mixed_rows = [
        *tomorrow_rows,
        _make_row(
            exact_past,
            last_read=None,
            first_weather_day=no_gfs_prepared.first_weather_day,
            prepared_at=_BASE_TIME + timedelta(minutes=10),
        ),
    ]
    hit_filtered, _ = _candidate(day, mixed_rows, monkeypatch)
    hit_unfiltered, _ = _candidate(day, mixed_rows, monkeypatch)
    filtered_hit = hit_filtered.applied(no_gfs_prepared)
    unfiltered_hit, unfiltered_hit_reason = _unfiltered_applied(
        hit_unfiltered, mixed_rows, no_gfs_prepared
    )
    assert filtered_hit is not None
    assert unfiltered_hit is not None
    assert hit_filtered.reason == unfiltered_hit_reason == "ready"
    assert kept_past.first_difference(filtered_hit, unfiltered_hit) == ""
    assert kept_past.first_difference(full_no_gfs_met, filtered_hit[1]) == ""

    # 2. DST spring-forward (23h) and fall-back (25h) days in Europe/Berlin.
    for case_name, expected_hours in (("hours_23", 23), ("hours_25", 25)):
        dst_case = CENTRE_CASES[case_name]()
        dst_day = dst_case.day
        dst_record = BaseRecord(dst_case.plant.inputs)
        dst_kept: dict[date, DayPast] = {}
        dst_full = centre_forecast(
            OPEN_BLEND_V7, dst_record, dst_case.centre, dst_day, keep=dst_kept
        )
        assert dst_full.status == "issued"
        assert len(dst_full.hours) == expected_hours
        dst_prepared = _prepared_from(dst_case.plant.inputs, dst_case.centre)
        dst_rows = [
            _make_row(
                dst_kept[dst_day],
                last_read=None,
                first_weather_day=dst_prepared.first_weather_day,
                prepared_at=_BASE_TIME,
            )
        ]
        dst_filtered, _ = _candidate(dst_day, dst_rows, monkeypatch)
        dst_unfiltered, _ = _candidate(dst_day, dst_rows, monkeypatch)
        f_out = dst_filtered.applied(dst_prepared)
        u_out, u_reason = _unfiltered_applied(dst_unfiltered, dst_rows, dst_prepared)
        assert f_out is not None
        assert u_out is not None
        assert dst_filtered.reason == u_reason == "ready"
        assert kept_past.first_difference(f_out, u_out) == ""
        assert kept_past.first_difference(dst_full, f_out[1]) == ""

    # 3. `last_read` mismatch vs match (old readings).
    long_inputs = invented_plant((TOMORROW,), 200)
    yesterday = TOMORROW - 2 * DAY
    stale_inputs = without_readings_since(long_inputs, yesterday - 13 * DAY)
    stale_record = BaseRecord(stale_inputs)
    stale_centre = CENTRE_CASES["tracker"]().centre
    actual_last = last_reading(stale_record, TOMORROW, ())
    assert actual_last is not None
    wrong_last = actual_last - DAY
    old: OldReadings | None = at_age(actual_last, yesterday)
    assert old is not None
    full_old = centre_forecast(
        OPEN_BLEND_V7, stale_record, stale_centre, TOMORROW, old_readings=old
    )
    assert full_old.status == "issued"
    matching_old_past = prepare_day_past(
        OPEN_BLEND_V7,
        stale_record,
        stale_centre,
        TOMORROW,
        past_schedule.WITH_CENTRES,
        last_read=actual_last,
    )
    wrong_last_past = prepare_day_past(
        OPEN_BLEND_V7,
        stale_record,
        stale_centre,
        TOMORROW,
        past_schedule.WITH_CENTRES,
        last_read=wrong_last,
    )
    stale_prepared = _prepared_from(stale_inputs, stale_centre)

    # Row whose `row.last_read` disagrees with `past.year[0]` -> `full_record_required`.
    mismatch_rows = [
        _make_row(
            wrong_last_past,
            last_read=actual_last,
            first_weather_day=stale_prepared.first_weather_day,
            prepared_at=_BASE_TIME,
        )
    ]
    mm_filtered, _ = _candidate(TOMORROW, mismatch_rows, monkeypatch)
    mm_unfiltered, _ = _candidate(TOMORROW, mismatch_rows, monkeypatch)
    assert mm_filtered.applied(stale_prepared) is None
    mm_u_out, mm_u_reason = _unfiltered_applied(mm_unfiltered, mismatch_rows, stale_prepared)
    assert mm_u_out is None
    assert mm_filtered.reason == mm_u_reason == "full_record_required"

    # Matching `last_read` -> bit-identical hit matching `centre_forecast`.
    match_rows = [
        _make_row(
            matching_old_past,
            last_read=actual_last,
            first_weather_day=stale_prepared.first_weather_day,
            prepared_at=_BASE_TIME,
        )
    ]
    ok_filtered, _ = _candidate(TOMORROW, match_rows, monkeypatch)
    ok_unfiltered, _ = _candidate(TOMORROW, match_rows, monkeypatch)
    ok_f_out = ok_filtered.applied(stale_prepared)
    ok_u_out, ok_u_reason = _unfiltered_applied(ok_unfiltered, match_rows, stale_prepared)
    assert ok_f_out is not None
    assert ok_u_out is not None
    assert ok_filtered.reason == ok_u_reason == "ready"
    assert kept_past.first_difference(ok_f_out, ok_u_out) == ""
    assert kept_past.first_difference(full_old, ok_f_out[1]) == ""
