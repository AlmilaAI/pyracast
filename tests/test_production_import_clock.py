from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import cos, pi, pow, radians, sin
from zoneinfo import ZoneInfo

import pytest

from pyracast.plants.capacity import CapacityArray, Row
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import read_file

ZONE = ZoneInfo("Europe/Istanbul")
LATITUDE, LONGITUDE = 38, 32
YEAR = date(2025, 1, 1), date(2025, 12, 31)
JUNE = date(2026, 6, 1), date(2026, 7, 30)
WARNINGS = {"sun_offset_warning", "timestamp_edge_sun_mismatch"}


def panels(
    azimuth: float, tilt: float, *, assumed: bool = False, share: str = "1"
) -> CapacityArray:
    return CapacityArray(
        Decimal(share),
        "ground",
        "fixed",
        tilt=tilt,
        azimuth=azimuth,
        provenance={"azimuth": "assumed"} if assumed else {},
    )


def light_on(panel: CapacityArray, moment: datetime) -> float:
    """Cloudless light in W/m2 on a plane, from the usual sun position formulas."""
    assert panel.tilt is not None
    assert panel.azimuth is not None
    turn = 2 * pi * (moment.timetuple().tm_yday - 81) / 365
    equation = 9.87 * sin(2 * turn) - 7.53 * cos(turn) - 1.5 * sin(turn)
    clock = moment.hour + moment.minute / 60 + (4 * LONGITUDE + equation) / 60
    hour_angle = radians(15 * (clock - 12))
    declination, latitude = radians(23.45) * sin(turn), radians(LATITUDE)
    east = -cos(declination) * sin(hour_angle)
    north = sin(declination) * cos(latitude) - cos(declination) * sin(latitude) * cos(hour_angle)
    up = sin(declination) * sin(latitude) + cos(declination) * cos(latitude) * cos(hour_angle)
    if up <= 0.01:
        return 0.0
    beam = 1361 * pow(0.7, pow(up, -0.678))
    tilt, azimuth = radians(panel.tilt), radians(panel.azimuth)
    facing = sin(tilt) * (east * sin(azimuth) + north * cos(azimuth)) + cos(tilt) * up
    return beam * max(0.0, facing) + 0.1 * beam * (1 + cos(tilt)) / 2


def reviewed(
    built: tuple[CapacityArray, ...],
    period: tuple[date, date],
    *,
    logger: str = "Europe/Istanbul",
    stated: tuple[CapacityArray, ...] | None = None,
    edge: str = "start",
    dim_months: tuple[int, ...] = (),
    months_an_hour_ahead: tuple[int, ...] = (),
) -> Analysis:
    """The true hourly output of a 10 MW plant, its hours named by the clock of its logger."""
    first, last = period
    midnight = datetime(first.year, first.month, first.day, tzinfo=ZONE).astimezone(UTC)
    lines = []
    for hour in range(24 * ((last - first).days + 1)):
        start = midnight + timedelta(hours=hour)
        light = sum(
            float(panel.dc_share) * light_on(panel, start + timedelta(minutes=15 * i + 7.5))
            for panel in built
            for i in range(4)
        )
        if start.astimezone(ZONE).month in dim_months:
            light *= 0.5
        written = start.astimezone(ZoneInfo(logger))
        if written.month in months_an_hour_ahead:
            written += timedelta(hours=1)
        lines.append(f"{written:%Y-%m-%d %H:%M},{min(10000.0, 10 * light / 4):.1f}")
    return analysed(lines, built if stated is None else stated, edge)


def analysed(lines: list[str], stated: tuple[CapacityArray, ...], edge: str = "start") -> Analysis:
    return analyse_file(
        read_file("\n".join(["time,kW", *lines]).encode(), "csv"),
        {"timestamp_edge": edge},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12, arrays=stated),),
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


SOUTH = (panels(180, 30),)
WINTER = [
    {"first_day": "2025-01-01", "last_day": "2025-03-31"},
    {"first_day": "2025-11-01", "last_day": "2025-12-31"},
]


def test_a_correct_year_passes() -> None:
    review = reviewed(SOUTH, YEAR).review
    assert "refusal_code" not in review
    assert not WARNINGS & set(review["warnings"])


def test_the_months_of_a_logger_that_keeps_winter_time_are_named() -> None:
    result = reviewed(SOUTH, YEAR, logger="Europe/Athens")
    assert result.review["refusal_code"] == "sun_offset_exceeded"
    assert -70 < result.review["offset_minutes"] < -50
    assert result.review["offset_periods"] == WINTER
    assert result.rows == []


def test_a_dim_season_is_judged_like_the_others() -> None:
    """Snow and shade can halve the winter of a plant."""
    winter = (11, 12, 1, 2, 3)
    late = reviewed(SOUTH, YEAR, logger="Europe/Athens", dim_months=winter).review
    assert (late["refusal_code"], late["offset_periods"]) == ("sun_offset_exceeded", WINTER)
    for built in (SOUTH, (panels(270, 30),)):
        review = reviewed(built, YEAR, dim_months=winter).review
        assert "refusal_code" not in review
        assert not WARNINGS & set(review["warnings"])


def test_a_logger_in_summer_time_is_named_before_the_direction_is_stated() -> None:
    """A tilted plant is brighter in winter than the flat panels it is compared with."""
    stated = (panels(180, 30, assumed=True),)
    correct = reviewed(SOUTH, YEAR, stated=stated).review
    assert not WARNINGS & set(correct["warnings"])
    summer = reviewed(SOUTH, YEAR, stated=stated, months_an_hour_ahead=(5, 6, 7, 8)).review
    assert "sun_offset_warning" in summer["warnings"]
    assert [period["first_day"][:7] for period in summer["offset_periods"]] == ["2025-05"]


def test_a_file_that_is_wrong_from_end_to_end_names_no_months() -> None:
    review = reviewed(SOUTH, (date(2025, 1, 1), date(2025, 2, 28)), logger="Europe/Athens").review
    assert review["refusal_code"] == "sun_offset_exceeded"
    assert "offset_periods" not in review


@pytest.mark.parametrize(
    "built",
    [
        (panels(90, 10),),
        (panels(90, 30),),
        (panels(270, 30),),
        (panels(240, 30),),
        (panels(90, 30, share="0.5"), panels(270, 30, share="0.5")),
    ],
)
def test_a_correct_file_of_a_plant_facing_any_side_is_accepted(
    built: tuple[CapacityArray, ...],
) -> None:
    review = reviewed(built, JUNE).review
    assert "refusal_code" not in review
    assert not WARNINGS & set(review["warnings"])


def test_a_year_of_a_south_west_plant_is_not_advised_the_wrong_edge() -> None:
    review = reviewed((panels(240, 30),), YEAR).review
    assert "refusal_code" not in review
    assert not WARNINGS & set(review["warnings"])


def test_a_clock_an_hour_off_is_found_on_panels_that_face_one_side() -> None:
    assert (
        reviewed((panels(270, 30),), JUNE, logger="Etc/GMT-2").review["refusal_code"]
        == "sun_offset_exceeded"
    )


@pytest.mark.parametrize(
    "stated",
    [
        (),
        (panels(180, 30, assumed=True),),
        (CapacityArray(Decimal(1), "roof", "fixed", tilt=30),),
        (CapacityArray(Decimal(1), "ground", "dual_axis"),),
    ],
)
def test_an_unknown_direction_is_warned_about_but_not_refused(
    stated: tuple[CapacityArray, ...],
) -> None:
    result = reviewed((panels(90, 30),), JUNE, stated=stated)
    assert "refusal_code" not in result.review
    assert "sun_offset_warning" in result.review["warnings"]
    assert result.rows
    # No roof moves its output by the three hours between UTC and plant time.
    assert (
        reviewed(SOUTH, JUNE, stated=stated, logger="UTC").review["refusal_code"]
        == "sun_offset_exceeded"
    )


def test_a_few_cloudy_days_of_a_one_sided_roof_are_accepted() -> None:
    """Clouds bring the middle of an east roof's day from the morning back to noon."""
    east, flat = (panels(90, 30),), (panels(180, 0),)
    lines = [
        f"{at:%Y-%m-%d %H:%M},{light_on(panel, at - timedelta(hours=2.5)) * share:.1f}"
        for day, (panel, share) in enumerate([(*east, 9), (*flat, 1), (*flat, 1)], 1)
        for at in (datetime(2026, 6, day, hour) for hour in range(24))
    ]
    for shift, refused in ((0, False), (3, True)):
        moved = [
            f"{datetime.fromisoformat(line[:16]) - timedelta(hours=shift)},{line[17:]}"
            for line in lines
        ]
        review = analysed(moved, east).review
        assert (review.get("refusal_code") == "sun_offset_exceeded") is refused
        assert refused or not WARNINGS & set(review["warnings"])
