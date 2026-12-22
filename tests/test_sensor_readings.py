from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from math import cos, pi

import pytest

from pyracast.plants.capacity import Row
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import read_file
from pyracast.plants.sensor_readings import SensorSeries, Site, mark_light_jumps

SITE = Site("Europe/Istanbul", 40, 29)
JULY = datetime(2026, 7, 1)
QUARTER = timedelta(minutes=15)


def analyse(
    text: str, *, zone: str = SITE.timezone, latitude: float = SITE.latitude, **answers: str
) -> Analysis:
    return analyse_file(
        read_file(text.encode(), "csv"),
        {"timestamp_edge": "start", **answers},
        zone=zone,
        latitude=latitude,
        longitude=SITE.longitude,
        basis="net_export",
        capacities=(Row(1, date(2025, 1, 1), 10, 12),),
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


def sunlight(moment: datetime) -> float:
    """Share of a cloudless noon at a July clock time in Istanbul, zero at night."""
    hours = moment.hour + moment.minute / 60 - 13
    return max(0.0, cos(pi * hours / 14.5)) if abs(hours) < 12 else 0.0


def day_file(
    heading: str, cell: Callable[[datetime], object], days: int = 1, start: datetime = JULY
) -> str:
    moments = [start + i * QUARTER for i in range(96 * days)]
    rows = (f"{m},{8000 * sunlight(m):.1f},{cell(m)}" for m in moments)
    return "\n".join([f"Tarih,Uretim (kW),{heading}", *rows])


def light(moment: datetime) -> str:
    return f"{950 * sunlight(moment):.1f}"


def temperature(moment: datetime) -> str:
    return f"{18 + 40 * sunlight(moment) + moment.minute / 100:.2f}"


def marked(series: SensorSeries) -> dict[str, int]:
    return dict(Counter(str(r.mark) for r in series.readings))


@pytest.mark.parametrize(
    ("heading", "plane"),
    [
        ("I\u015f\u0131n\u0131m (W/m\u00b2)", "unknown"),
        ("E\u011fik d\u00fczlem \u0131\u015f\u0131n\u0131m\u0131", "panel"),
        ("PANEL I\u015eINIMI", "panel"),
        ("Yatay \u0131\u015f\u0131n\u0131m", "horizontal"),
        ("POA_irradiance", "panel"),
        ("GHI", "horizontal"),
        ("Solar Radiation", "unknown"),
        ("Sensor W/m2", "unknown"),
    ],
)
def test_light_is_recognised_with_the_plane_its_heading_names(heading: str, plane: str) -> None:
    result = analyse(day_file(heading, light))
    assert result.review["questions"] == []
    assert result.review["column"] == "Uretim (kW)"
    (found,) = result.sensors
    assert (found.column.quantity, found.column.plane) == ("light", plane)
    assert found.readings[52].value == pytest.approx(950)
    assert result.review["sensors"] == [
        {
            "quantity": "light",
            "plane": plane,
            "column": heading,
            "interval_minutes": 15,
            "first_day": "2026-07-01",
            "last_day": "2026-07-01",
            "coverage_percent": 100,
        }
    ]


@pytest.mark.parametrize(
    "heading", ["Panel S\u0131cakl\u0131\u011f\u0131 (\u00b0C)", "Module temperature", "PV temp"]
)
def test_panel_temperature_is_recognised(heading: str) -> None:
    (found,) = analyse(day_file(heading, temperature)).sensors
    assert (found.column.quantity, found.column.plane) == ("panel_temperature", "")
    assert found.readings[52].value == pytest.approx(58)


@pytest.mark.parametrize(
    "heading",
    [
        "Ambient temperature",
        "Hava s\u0131cakl\u0131\u011f\u0131",
        "Diffuse irradiance",
        "R\u00fczgar",
    ],
)
def test_other_measurements_are_offered_as_before_and_never_stored(heading: str) -> None:
    result = analyse(day_file(heading, temperature))
    assert result.review["questions"] == ["column"]
    assert result.sensors == []


def test_irradiation_energy_is_not_taken_for_light() -> None:
    result = analyse(day_file("Irradiation (kWh/m2)", light), column="Uretim (kW)")
    assert result.sensors == []


def test_production_is_the_same_with_and_without_the_sensor_columns() -> None:
    text = day_file("Light", light, days=4)
    bare = analyse("\n".join(line.rpartition(",")[0] for line in text.splitlines()))
    full = analyse(text)
    assert full.sensors
    assert bare.review["sensors"] == []
    assert [(r.starts_at, r.energy_mwh, r.quality) for r in full.rows] == [
        (r.starts_at, r.energy_mwh, r.quality) for r in bare.rows
    ]
    full.review["sensors"] = []
    assert full.review == bare.review


@pytest.mark.parametrize("unit", ["W/m2", "kW/m2"])
@pytest.mark.parametrize("scale", [1, 1000])
def test_the_values_decide_between_watts_and_kilowatts(unit: str, scale: int) -> None:
    result = analyse(day_file(f"Irradiance ({unit})", lambda m: f"{950 * sunlight(m) / scale:.5f}"))
    assert max(r.value for r in result.sensors[0].readings) == pytest.approx(950, abs=0.1)


def test_values_no_light_sensor_can_read_are_neither_stored_nor_offered() -> None:
    result = analyse(day_file("Irradiance", lambda m: f"{90000 * sunlight(m):.0f}"))
    assert result.review["questions"] == []
    assert result.sensors == []
    assert len(result.rows) == 96


def test_a_file_with_only_a_light_like_heading_still_offers_it() -> None:
    result = analyse("Tarih,Radiation park\n2026-07-01 12:00,8000\n2026-07-01 13:00,7900\n")
    assert [o["column"] for o in result.review["column_options"]] == ["Radiation park"]


def test_hourly_production_keeps_quarter_hour_light() -> None:
    rows = ["Tarih,Uretim (kW),Isinim"]
    for i in range(96):
        moment = JULY + i * QUARTER
        power = "" if moment.minute else f"{8000 * sunlight(moment):.1f}"
        rows.append(f"{moment},{power},{light(moment)}")
    result = analyse("\n".join(rows))
    assert result.review["interval_minutes"] == 60
    assert (len(result.rows), result.review["refused"], result.review["gap_intervals"]) == (
        24,
        0,
        0,
    )
    (found,) = result.sensors
    assert (found.interval_minutes, len(found.readings)) == (15, 96)


@pytest.mark.parametrize("beside", ["Ortam sicakligi", "Alarm"])
@pytest.mark.parametrize("unit", ["kW", "kWh"])
def test_other_quarter_hour_columns_do_not_shorten_hourly_production(
    beside: str, unit: str
) -> None:
    rows = [f"Tarih,Uretim ({unit}),Isinim,{beside}"]
    for i in range(96):
        moment = JULY + i * QUARTER
        power = "" if moment.minute else f"{8000 * sunlight(moment):.1f}"
        other = "normal" if beside == "Alarm" else temperature(moment)
        rows.append(f"{moment},{power},{light(moment)},{other}")
    text = "\n".join(rows)
    first = analyse(text)
    assert first.review["interval_minutes"] == 60
    assert first.review["column_options"][0]["inferred_unit"] == unit
    assert first.review["questions"] == ([] if beside == "Alarm" else ["column"])
    result = analyse(text, column=f"Uretim ({unit})")
    assert (len(result.rows), result.review["refused"]) == (24, 0)
    assert float(max(r.energy_mwh for r in result.rows)) == pytest.approx(8)
    assert len(result.sensors[0].readings) == 96


def test_end_stamps_shift_each_series_by_its_own_length() -> None:
    rows = ["Tarih,Uretim (kW),Isinim"]
    for i in range(1, 97):
        moment = JULY + i * QUARTER
        power = "" if moment.minute else "5000"
        rows.append(f"{moment},{power},{i}")
    result = analyse("\n".join(rows), timestamp_edge="end")
    midnight = datetime(2026, 6, 30, 21, tzinfo=UTC)
    assert result.rows[0].starts_at == result.sensors[0].readings[0].starts_at == midnight


def test_decimal_commas_and_missing_readings() -> None:
    result = analyse(
        "Tarih;Uretim (kW);Isinim;Modul sicakligi\n"
        "01.07.2026 12:00;8000,5;905,5;51,25\n"
        "01.07.2026 12:15;8001,5;;52,5\n"
        "01.07.2026 12:30;8002,5;bozuk;53,5\n"
        "01.07.2026 12:45;8003,5;0,0;54,5\n"
        "01.07.2026 13:00;8004,5;907,5;55,5\n"
    )
    noon = datetime(2026, 7, 1, 9, tzinfo=UTC)
    readings, temperatures = (s.readings for s in result.sensors)
    assert [(r.starts_at, r.value) for r in readings] == [
        (noon, 905.5),
        (noon + 3 * QUARTER, 0),
        (noon + 4 * QUARTER, 907.5),
    ]
    assert len(temperatures) == 5


def test_two_light_sensors_need_one_choice() -> None:
    text = day_file("Isinim 1,Isinim 2", lambda m: f"{light(m)},{900 * sunlight(m):.1f}")
    result = analyse(text)
    assert result.review["questions"] == ["light_column"]
    assert result.review["light_options"] == ["Isinim 1", "Isinim 2"]
    (found,) = analyse(text, light_column="Isinim 2").sensors
    assert max(r.value for r in found.readings) == pytest.approx(900)


def test_light_on_the_panels_is_kept_without_asking() -> None:
    result = analyse(day_file("GHI,POA", lambda m: f"{light(m)},{900 * sunlight(m):.1f}"))
    assert result.review["questions"] == []
    assert [s.column.heading for s in result.sensors] == ["POA"]


def test_the_repeated_hour_of_a_clock_change_stays_missing() -> None:
    result = analyse(day_file("Light", light, start=datetime(2026, 10, 25)), zone="Europe/Berlin")
    starts = {r.starts_at for r in result.sensors[0].readings}
    assert len(starts) == 92
    assert not {datetime(2026, 10, 25, h, tzinfo=UTC) for h in (0, 1)} & starts


def test_impossible_night_and_frozen_readings_are_marked_and_kept() -> None:
    def cell(moment: datetime) -> str:
        if moment.hour == 2:
            return "35"
        if moment.hour == 11 and moment.minute == 0:
            return "2500"
        return "640" if 14 <= moment.hour < 17 else light(moment)

    (found,) = analyse(day_file("Isinim", cell)).sensors
    assert marked(found) == {"": 79, "night_offset": 4, "impossible": 1, "frozen": 12}
    assert len(found.readings) == 96


def test_a_dead_sensor_in_daylight_is_frozen_but_a_dark_night_is_not() -> None:
    (found,) = analyse(
        day_file("Isinim", lambda m: "0" if m.day == 2 else f"{1 + float(light(m))}", days=3)
    ).sensors
    zone_days = Counter(SITE.day(r.starts_at).day for r in found.readings if r.mark == "frozen")
    assert set(zone_days) == {2}
    assert zone_days[2] > 50


def test_a_shaded_dusk_and_dawn_are_not_one_frozen_day() -> None:
    (found,) = analyse(
        day_file("Isinim", lambda m: light(m) if 7 <= m.hour < 19 else "0", days=3)
    ).sensors
    assert marked(found) == {"": 288}


def test_a_stuck_column_is_no_sensor() -> None:
    result = analyse(day_file("Isinim", lambda _: "0"))
    assert result.sensors == []
    assert len(result.rows) == 96


def test_a_light_level_that_jumps_is_marked_until_it_has_lasted() -> None:
    start = datetime(2026, 3, 1)

    def cell(moment: datetime) -> str:
        if moment == datetime(2026, 6, 3, 13):
            return "2500"
        return f"{(400 if moment.month < 6 else 1000) * sunlight(moment):.1f}"

    (found,) = analyse(day_file("Isinim", cell, days=214, start=start)).sensors
    cut = next(i for i, r in enumerate(found.readings) if SITE.day(r.starts_at).month == 6)
    before = found.readings[:cut]
    series = SensorSeries(found.column, 15, found.readings[cut:])
    mark_light_jumps(series, [], SITE)
    assert "jump" not in marked(series)
    mark_light_jumps(series, before, SITE)
    jumped = {SITE.day(r.starts_at).month for r in series.readings if r.mark == "jump"}
    assert jumped == {6, 7}


def test_a_dark_winter_has_no_daylight_to_cover_or_compare() -> None:
    result = analyse(
        day_file("Isinim", lambda m: str(3 + m.hour % 5), start=datetime(2026, 1, 5)), latitude=80
    )
    (found,) = result.sensors
    assert result.review["sensors"][0]["coverage_percent"] == 0
    mark_light_jumps(found, [], Site(SITE.timezone, 80, SITE.longitude))
    assert marked(found) == {"": 96}


@pytest.mark.parametrize(
    "readings",
    [
        "2026-07-01 14:00,,900\n2026-07-01 14:20,,800\n",
        "2026-12-01 12:00,,900\n2026-12-01 13:00,,800\n",
    ],
    ids=["no usable step", "not measured yet"],
)
def test_unusable_light_never_refuses_the_production_beside_it(readings: str) -> None:
    result = analyse(
        "Tarih,Uretim (kW),Isinim\n2026-07-01 12:00,8000,\n2026-07-01 13:00,7900,\n" + readings
    )
    assert len(result.rows) == 2
    assert "refusal_code" not in result.review
    assert result.sensors == []
