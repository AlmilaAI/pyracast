from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import cos, pi, pow, radians, sin
from zoneinfo import ZoneInfo

import pytest

from pyracast.plants.capacity import CapacityArray, Row, StorageSpec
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


def test_dual_axis_is_a_known_orientation_for_clock_review() -> None:
    declared = (CapacityArray(Decimal(1), "ground", "dual_axis"),)
    review = reviewed(SOUTH, JUNE, stated=declared).review
    assert "refusal_code" not in review
    assert not WARNINGS & set(review["warnings"])
    shifted = reviewed(SOUTH, JUNE, stated=declared, logger="Etc/GMT-2")
    assert shifted.review["refusal_code"] == "sun_offset_exceeded"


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
        (CapacityArray(Decimal(1), "ground", "other", other_description="Seasonal"),),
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


def _hourly_day(day: date, *, scale: float = 1.0, hours: range = range(24)) -> list[str]:
    rows = []
    for hour in hours:
        kw = 6000.0 * scale * max(0.0, sin(pi * (hour - 6) / 13)) if 6 <= hour <= 18 else 0.0
        rows.append(f"{day.isoformat()} {hour:02d}:00,{kw:.1f}")
    return rows


def test_daylight_sample_previews_complete_day_before_timestamp_edge_is_answered() -> None:
    lines = [
        *_hourly_day(date(2026, 6, 20), scale=1.4, hours=range(6, 24)),
        *_hourly_day(date(2026, 6, 21), scale=1.0, hours=range(24)),
    ]
    result = analyse_file(
        read_file("\n".join(["time,kW", *lines]).encode(), "csv"),
        {},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert result.review["questions"] == ["timestamp_edge"]
    assert not result.refused
    assert "duplicates" not in result.review
    sample = result.review["daylight_sample"]
    assert sample["day"] == "2026-06-21"
    assert sample["explicit"] is False
    assert sample["base_edge"] == "start"
    assert sample["interval_minutes"] == 60
    assert len(sample["points"]) == 24
    assert sample["day_start"] < sample["sunrise"] < sample["sunset"] < sample["day_end"]


def test_daylight_sample_handles_turkish_explicit_bounds_utf16_and_quoted_csv() -> None:
    rows = [
        f'2026-06-21 {h:02d}:00;2026-06-21 {h + 1:02d}:00;"a,b";{5000 if 7 <= h < 18 else 0}'
        for h in range(24)
    ]
    csv_text = "BAŞLANGIÇ;BİTİŞ;Not;Üretim kW\n" + "\n".join(rows)
    result = analyse_file(
        read_file(csv_text.encode("utf-16"), "csv"),
        {},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert result.review["questions"] == []
    sample = result.review["daylight_sample"]
    assert sample["explicit"] is True
    assert sample["base_edge"] == ""
    assert sample["interval_minutes"] == 60
    assert max(p["power_mw"] for p in sample["points"]) == pytest.approx(5.0)


def test_daylight_sample_omitted_for_storage_polar_dateline_flat_and_unpicked_column() -> None:
    csv_bytes = "\n".join(["time,kW", *_hourly_day(date(2026, 6, 21))]).encode()
    storage = analyse_file(
        read_file(csv_bytes, "csv"),
        {"timestamp_edge": "start"},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12, storage=StorageSpec(present=True)),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert "daylight_sample" not in storage.review

    polar = analyse_file(
        read_file(csv_bytes, "csv"),
        {"timestamp_edge": "start"},
        zone="Europe/Oslo",
        latitude=69.65,
        longitude=18.96,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert "daylight_sample" not in polar.review

    dateline = analyse_file(
        read_file(csv_bytes, "csv"),
        {"timestamp_edge": "start"},
        zone="Pacific/Kiritimati",
        latitude=1.87,
        longitude=-157.4,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    kiri = dateline.review["daylight_sample"]
    assert kiri["day_start"] < kiri["sunrise"] < kiri["sunset"] < kiri["day_end"]

    midnight_sun = analyse_file(
        read_file("\n".join(["time,kW", *_hourly_day(date(2026, 5, 18))]).encode(), "csv"),
        {"timestamp_edge": "start"},
        zone="Europe/Oslo",
        latitude=69.65,
        longitude=18.96,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert "daylight_sample" not in midnight_sun.review

    flat_lines = [f"2026-06-21 {h:02d}:00,200" for h in range(24)]
    flat = analyse_file(
        read_file("\n".join(["time,kW", *flat_lines]).encode(), "csv"),
        {"timestamp_edge": "start"},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert "daylight_sample" not in flat.review

    two_cols = [
        f"2026-06-21 {h:02d}:{m:02d},{5000 if 7 <= h < 18 else 0},"
        f"{5000 if m == 0 and 7 <= h < 18 else ''}"
        for h in range(24)
        for m in (0, 15, 30, 45)
    ]
    raw_two = read_file("\n".join(["time,Fast kW,Hourly kW", *two_cols]).encode(), "csv")
    unpicked = analyse_file(
        raw_two,
        {},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert "column" in unpicked.review["questions"]
    assert "daylight_sample" not in unpicked.review

    picked = analyse_file(
        raw_two,
        {"column": "Hourly kW"},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert picked.review["daylight_sample"]["interval_minutes"] == 60

    leaking = [
        f"2026-06-21 {h:02d}:00,{4000 if h == 3 else (6000 if 7 <= h < 18 else 0)}"
        for h in range(24)
    ]
    with_night = analyse_file(
        read_file("\n".join(["time,kW", *leaking]).encode(), "csv"),
        {"timestamp_edge": "start"},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert with_night.review["night_zeroed"] == 1
    assert any(
        pt["start"].startswith("2026-06-21T00:00:00") and pt["power_mw"] == pytest.approx(4.0)
        for pt in with_night.review["daylight_sample"]["points"]
    )

    mixed_unknown_unit = [
        "Start,End,Generation",
        "2026-06-21 08:00,2026-06-21 09:00,1000",
        "2026-06-21 09:00,2026-06-21 10:00,1200",
        "2026-06-21 10:00,2026-06-21 10:15,1200",
        "2026-06-21 10:15,2026-06-21 10:30,1200",
        "2026-06-21 11:00,2026-06-21 12:00,1000",
    ]
    mixed_res = analyse_file(
        read_file("\n".join(mixed_unknown_unit).encode(), "csv"),
        {},
        zone=str(ZONE),
        latitude=LATITUDE,
        longitude=LONGITUDE,
        basis="net_export",
        capacities=(Row(1, date(2024, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert "unit" in mixed_res.review["questions"]
    assert "daylight_sample" not in mixed_res.review


def test_daylight_sample_preserves_dst_day_bounds_in_berlin() -> None:
    berlin = ZoneInfo("Europe/Berlin")
    for day, expected_hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
        start = datetime(day.year, day.month, day.day, tzinfo=berlin).astimezone(UTC)
        rows = [
            f"{(start + timedelta(hours=i)).astimezone(berlin).isoformat()},"
            f"{5000 if 7 <= (start + timedelta(hours=i)).astimezone(berlin).hour < 17 else 0}"
            for i in range(expected_hours)
        ]
        res = analyse_file(
            read_file("\n".join(["time,kW", *rows]).encode(), "csv"),
            {"timestamp_edge": "start"},
            zone="Europe/Berlin",
            latitude=52.52,
            longitude=13.405,
            basis="net_export",
            capacities=(Row(1, date(2024, 1, 1), 10, 12),),
            cutoff=datetime(2026, 11, 1, tzinfo=UTC),
        )
        sample = res.review["daylight_sample"]
        span = datetime.fromisoformat(sample["day_end"]) - datetime.fromisoformat(
            sample["day_start"]
        )
        assert span == timedelta(hours=expected_hours)
        assert len(sample["points"]) == expected_hours
