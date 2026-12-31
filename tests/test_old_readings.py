from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from functools import cache
from hashlib import sha256

import numpy as np
import pytest

from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    FloatArray,
    HourForecast,
    Member,
    MethodInput,
)
from pyracast.shared_correction import centre_version, version
from pyracast.shared_correction.base_record import BaseRecord, InverterAcInService
from pyracast.shared_correction.centre_base import ENSEMBLE, MET_OFFICE, WEATHERNEXT
from pyracast.shared_correction.centre_light import CentreWeather
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V7,
    DayAtIssue,
    DayMembers,
    DayPast,
    NotLearntError,
    WithheldError,
    apply_day,
    centre_forecast,
    leaning,
    prepare_day_past,
)
from pyracast.shared_correction.old_readings import (
    OldReadings,
    old_readings,
    share_of_the_year,
)
from pyracast.shared_correction.repaired_base import YearBase
from pyracast.shared_correction.version import BaseDiagnostics
from tests.support.last_days import CENTRE_CASES, TOMORROW, without_readings_since
from tests.support.shared_correction import (
    DAY,
    invented_plant,
    with_meter,
    with_stations_out,
    without_runs,
)

YESTERDAY = TOMORROW - 2 * DAY
RECORD_DAYS = 200


@cache
def _plant() -> MethodInput:
    return invented_plant((TOMORROW,), RECORD_DAYS)


@cache
def _centre() -> CentreWeather:
    return CENTRE_CASES["tracker"]().centre


@cache
def _record(days_unread: int) -> BaseRecord:
    return BaseRecord(without_readings_since(_plant(), YESTERDAY - (days_unread - 1) * DAY))


def _old(days_unread: int) -> OldReadings:
    old = old_readings(_record(days_unread), TOMORROW, YESTERDAY)
    assert old is not None
    return old


def _powers(day: DayForecast) -> FloatArray:
    return np.array([hour.power_mw for hour in day.hours], np.float64)


def _model(day: DayForecast) -> str | None:
    assert isinstance(day.diagnostics, BaseDiagnostics)
    return day.diagnostics.model


def _one_hour(power_mw: float) -> DayForecast:
    hour = HourForecast(datetime(2026, 12, 22, 9, tzinfo=UTC), power_mw, "analog")
    return DayForecast(TOMORROW, "issued", (), (hour,), DayDiagnostics({}, {}, None, 0, 0), None)


@pytest.mark.parametrize(
    ("days", "present_mw", "of_the_year_mw", "expected_mw"),
    [
        (7, 8, 4, 7.402669),
        (14, 8, 4, 6.894538),
        (15, 8, 4, 6.828427),
        (30, 4, 8, 6),
        (60, 8, 4, 5),
        (120, 8, 4, 4.25),
    ],
)
def test_the_older_the_readings_the_nearer_the_forecast_to_the_level_of_the_year(
    days: int, present_mw: float, of_the_year_mw: float, expected_mw: float
) -> None:
    day = leaning(_one_hour(present_mw), _one_hour(of_the_year_mw), share_of_the_year(days))

    assert day.hours[0].power_mw == pytest.approx(expected_mw, abs=5e-7)


@pytest.mark.parametrize(
    ("days_unread", "last_readable", "days"),
    [
        (1, YESTERDAY, 1),
        (14, YESTERDAY, 14),
        # Of the day after tomorrow, whose readings two days before are those of today.
        (14, YESTERDAY - DAY, 13),
    ],
)
def test_the_age_is_counted_from_the_last_reading_to_the_last_that_could_be_known(
    days_unread: int, last_readable: date, days: int
) -> None:
    old = old_readings(_record(days_unread), TOMORROW, last_readable)

    assert old == OldReadings(YESTERDAY - days_unread * DAY, days, share_of_the_year(days))


@pytest.mark.parametrize("last_readable", [YESTERDAY, YESTERDAY - DAY])
def test_the_newest_readings_that_can_be_known_are_not_old(last_readable: date) -> None:
    assert old_readings(BaseRecord(_plant()), TOMORROW, last_readable) is None


@pytest.mark.parametrize(("unlearnt_until", "days"), [(YESTERDAY, None), (YESTERDAY - 3 * DAY, 3)])
def test_a_reading_that_teaches_nothing_was_read_all_the_same(
    unlearnt_until: date, days: int | None
) -> None:
    unlearnt = [hour.start for hour in _plant().meter if hour.start.date() <= unlearnt_until]

    old = old_readings(_record(14), TOMORROW, YESTERDAY, unlearnt)

    assert (old.days if old else None) == days


def test_a_reading_of_the_night_makes_the_others_no_younger() -> None:
    world = BaseRecord(_plant()).world
    lit = {start.replace(tzinfo=UTC) for start in world.starts[world.daylight].tolist()}
    unread_since = YESTERDAY - 13 * DAY
    nights = with_meter(
        _plant(),
        lambda hour: (
            hour.energy_mwh if hour.start.date() < unread_since or hour.start not in lit else None
        ),
    )
    assert max(hour.start.date() for hour in nights.meter) == YESTERDAY

    old = old_readings(BaseRecord(nights), TOMORROW, YESTERDAY)

    assert old is not None
    assert old.days == 14


@pytest.mark.parametrize(("counted", "known"), [(179, False), (180, True)])
def test_a_short_record_has_no_level_of_the_year(counted: int, *, known: bool) -> None:
    record = _record(RECORD_DAYS - counted)

    assert (old_readings(record, TOMORROW, YESTERDAY) is not None) is known


def test_the_level_of_the_year_is_the_median_until_the_last_reading() -> None:
    record, index = _record(20), len(_record(20).world.days) - 1
    until = index - 2 - 20
    newest = record.base.level(Member.IFS025, index)
    assert newest is not None

    level = YearBase(record.base, index, until).level(Member.IFS025, index)

    assert level is not None
    known = newest[: until + 3]
    assert level[index] == np.median(known[np.isfinite(known)])
    assert level[index] != newest[index]
    np.testing.assert_array_equal(level[:index], newest[:index])


def test_a_level_of_more_than_a_year_ago_no_longer_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    record, index = _record(20), len(_record(20).world.days) - 1
    newest = record.base.level(Member.IFS025, index)
    assert newest is not None
    monkeypatch.setattr("pyracast.shared_correction.repaired_base.YEAR_DAYS", 30)

    level = YearBase(record.base, index, index - 22).level(Member.IFS025, index)

    assert level is not None
    assert level[index] == np.median(newest[index - 20 - 29 : index - 20 + 1])


def test_a_weather_model_begun_since_the_last_reading_has_no_level_of_the_year() -> None:
    first_run = YESTERDAY - 13 * DAY
    record = BaseRecord(
        without_runs(
            without_readings_since(_plant(), first_run),
            lambda run: run.member is Member.IFS025 and run.day < first_run,
        )
    )
    index = record.world.days.index(TOMORROW)

    of_the_year = YearBase(record.base, index, index - 2 - 14)

    assert of_the_year.level(Member.IFS025, index) is None
    assert of_the_year.levelled(index) == tuple(m for m in Member if m is not Member.IFS025)


@pytest.mark.parametrize(
    ("days_unread", "model"), [(14, "centres_last_days_and_second"), (15, "centres")]
)
def test_the_forecast_lies_between_that_of_the_newest_level_and_that_of_the_year(
    days_unread: int, model: str
) -> None:
    record, old = _record(days_unread), _old(days_unread)

    def asked(share: float) -> DayForecast:
        return centre_forecast(
            OPEN_BLEND_V7, record, _centre(), TOMORROW, old_readings=replace(old, share=share)
        )

    present = centre_forecast(OPEN_BLEND_V7, record, _centre(), TOMORROW)
    of_the_year = asked(1.0)
    day = asked(old.share)

    assert np.abs(_powers(of_the_year) - _powers(present)).max() > 0.1
    np.testing.assert_allclose(
        _powers(day),
        _powers(present) + old.share * (_powers(of_the_year) - _powers(present)),
        rtol=0,
        atol=1e-9,
    )
    assert (_model(day), day.diagnostics) == (model, present.diagnostics)


def test_a_level_of_the_year_that_no_forecast_may_have_leaves_the_day_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record, old = _record(14), _old(14)
    present = centre_forecast(OPEN_BLEND_V7, record, _centre(), TOMORROW)
    monkeypatch.setattr(version, "MAX_MEAN_LEVEL", 0.5)

    assert centre_forecast(OPEN_BLEND_V7, record, _centre(), TOMORROW, old_readings=old) == present


def test_a_day_that_the_level_of_the_year_cannot_answer_for_stays_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record, old = _record(14), _old(14)
    present = centre_forecast(OPEN_BLEND_V7, record, _centre(), TOMORROW)

    def withheld(*_: object) -> DayForecast:
        raise NotLearntError("outside_what_was_learnt:clear")

    monkeypatch.setattr(centre_version._AskedDay, "at_the_level_of_the_year", withheld)

    assert centre_forecast(OPEN_BLEND_V7, record, _centre(), TOMORROW, old_readings=old) == present


def test_the_laboratory_can_still_ask_for_the_two_levels_separately() -> None:
    record, old = _record(14), _old(14)
    version = centre_version.CENTRE_VERSIONS[OPEN_BLEND_V7]
    day = centre_version._AskedDay(version, version.fit_on(TOMORROW), record, _centre(), TOMORROW)
    actual = leaning(day.forecast(), day.at_the_level_of_the_year(old.last_read), old.share)
    assert actual == centre_forecast(OPEN_BLEND_V7, record, _centre(), TOMORROW, old_readings=old)


def _past_and_issue() -> tuple[DayPast, DayAtIssue]:
    inputs, centre, old = _record(14).inputs, _centre(), _old(14)
    day = TOMORROW
    members = DayMembers(
        tuple(Member), (*(m for m in Member if m != Member.GFS), ENSEMBLE, MET_OFFICE, WEATHERNEXT)
    )
    history = CentreWeather(
        {d: v for d, v in centre.ensemble.items() if d < day},
        {d: v for d, v in centre.met_office.items() if d < day},
        {},
        {d: v for d, v in centre.weathernext.items() if d < day},
    )
    past = prepare_day_past(
        OPEN_BLEND_V7,
        BaseRecord(replace(inputs, runs=())),
        history,
        day,
        members,
        last_read=old.last_read,
    )
    return past, DayAtIssue(
        inputs.slot_at,
        inputs.runs,
        CentreWeather(
            {day: centre.ensemble[day]},
            {day: centre.met_office[day]},
            {day: centre.clouds[day]},
            {day: centre.weathernext[day]},
        ),
        old,
    )


def test_one_past_answers_while_its_readings_grow_older() -> None:
    past, at_issue = _past_and_issue()
    inputs = _record(14).inputs
    days = []
    for last_readable in (YESTERDAY - DAY, YESTERDAY):
        old = old_readings(_record(14), TOMORROW, last_readable)
        full = centre_forecast(OPEN_BLEND_V7, _record(14), _centre(), TOMORROW, old_readings=old)
        days.append(apply_day(past, replace(at_issue, old_readings=old), inputs.plant))
        assert days[-1] == full
    assert days[0] != days[1]
    other = replace(_old(14), last_read=YESTERDAY - DAY)
    with pytest.raises(WithheldError, match="full_record_required"):
        apply_day(past, replace(at_issue, old_readings=other), inputs.plant)
    with pytest.raises(WithheldError, match="full_record_required"):
        apply_day(replace(past, year=None), at_issue, inputs.plant)


def test_one_past_answers_changes_to_the_days_power_and_weather() -> None:
    past, at_issue = _past_and_issue()
    saved = asdict(past)
    inputs, centre, old = _record(14).inputs, _centre(), _old(14)
    day = past.day
    loss = with_stations_out(inputs, day, day + DAY, 0.25)
    (facts,) = inputs.plant.facts_by_date
    capped = replace(facts, first_day=day, export_limit_mw=facts.export_limit_mw * 0.9)
    empty_ac: tuple[InverterAcInService, ...] = ()
    states = [
        (inputs.plant, empty_ac),
        (loss.inputs.plant, loss.inverter_ac),
        (replace(inputs.plant, facts_by_date=(facts, capped)), empty_ac),
        (inputs.plant, empty_ac),
    ]
    answers = [apply_day(past, at_issue, plant, ac) for plant, ac in states]
    for (plant, ac), answer in zip(states, answers, strict=True):
        full = centre_forecast(
            OPEN_BLEND_V7,
            BaseRecord(replace(inputs, plant=plant), ac),
            centre,
            day,
            old_readings=old,
        )
        assert answer == full
    assert answers[0] == answers[-1]
    assert answers[0] != answers[1]
    assert answers[0] != answers[2]
    fewer = replace(at_issue, runs=at_issue.runs[:-1])
    with pytest.raises(WithheldError, match="different_weather_models"):
        apply_day(past, fewer, inputs.plant)
    warmer = tuple(
        replace(run, hours=tuple(replace(hour, temperature_c=26.0) for hour in run.hours))
        for run in inputs.runs
    )
    changed_weather = apply_day(past, replace(at_issue, runs=warmer), inputs.plant)
    assert changed_weather != answers[0]
    assert changed_weather == centre_forecast(
        OPEN_BLEND_V7, BaseRecord(replace(inputs, runs=warmer)), centre, day, old_readings=old
    )
    rebuilt = prepare_day_past(
        OPEN_BLEND_V7,
        BaseRecord(replace(loss.inputs, runs=warmer), loss.inverter_ac),
        centre,
        day,
        past.members,
        last_read=old.last_read,
    )
    np.testing.assert_equal(asdict(rebuilt), saved)
    np.testing.assert_equal(asdict(past), saved)


def test_stored_past_binds_the_inputs_and_reproduces_every_hour() -> None:
    from pyracast.method_forecasts.past_codec import (
        DamagedPastError,
        KeptWeather,
        StoredPast,
        decode,
        encode,
    )

    past, at_issue = _past_and_issue()
    weather = KeptWeather(date(2025, 1, 1), (("sel", "hist"),))
    stored = StoredPast(past, weather)
    plant = _record(14).inputs.plant
    key = b"first selection"
    body = encode(stored, key)
    restored = decode(body, key)
    assert restored.weather == weather
    assert apply_day(restored.past, at_issue, plant) == apply_day(past, at_issue, plant)
    assert weather.history_sha256("sel", date(2025, 1, 1)) == "hist"
    assert weather.history_sha256("other", date(2025, 1, 1)) is None
    assert weather.history_sha256("sel", date(2025, 1, 2)) is None
    with pytest.raises(DamagedPastError):
        decode(body, b"other selection")
    with pytest.raises(DamagedPastError):
        decode(body[:-1], key)
    # An older bare DayPast encoded without weather evidence is refused as damaged.
    bare = encode(past, key)  # type: ignore[arg-type]
    with pytest.raises(DamagedPastError):
        decode(bare, key)
    for other in (
        "text",
        StoredPast(replace(past, starts=past.starts.astype("datetime64[ms]")), weather),
        StoredPast(replace(past, starts=np.zeros((1, 1, 1, 1), "datetime64[s]")), weather),
    ):
        with pytest.raises(ValueError):  # noqa: PT011 -- A type or a shape beyond the known ones.
            decode(encode(other, key), key)  # type: ignore[arg-type]
    assert (
        decode(
            encode(StoredPast(replace(past, record_days=np.int64(9)), weather), key),  # type: ignore[arg-type]
            key,
        ).past.record_days
        == 9
    )
    big = StoredPast(replace(past, starts=np.zeros(3 << 20, "datetime64[s]")), weather)
    with pytest.raises(ValueError, match="too large"):
        encode(big, key)
    trailing = body[32:] + b"more"
    with pytest.raises(DamagedPastError):
        decode(sha256(key + trailing).digest() + trailing, key)
