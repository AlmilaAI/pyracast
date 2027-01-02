import csv
import json
from collections.abc import Callable, Mapping
from datetime import date, timedelta
from itertools import count
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from scripts import kgup_accuracy

# Counted by hand from the invented rows below, in a year to come. The page's own tests show it.
FIXTURE = Path("tests/fixtures/kgup_accuracy.json")
# Absent until the page opens.
PUBLISHED = Path("web/src/features/public-site/kgup-accuracy.json")
MAY, JUNE = "2099-05-31", [f"2099-06-{day:02}" for day in range(1, 31)]
SETTLED = "settlement_injection"
CELL = {
    "plants",
    "output_wh",
    "model_error_wh",
    "plan_error_wh",
    "model_error_shares",
    "plan_error_shares",
}
PERIOD = {"first_day", "last_day", "yekdem", "other"}

type Row = dict[str, Any]
issues = count(1)


def hours(values: Mapping[int, int]) -> list[int | None]:
    return [values.get(hour) for hour in range(24)]


def slot_of(day: str, at: str = "15:05") -> str:
    return f"{date.fromisoformat(day) - timedelta(days=1)}T{at}:00+03:00"


def stop(day: str, at: str = "14:00") -> dict[str, Any]:
    """A stop called on a day, and when on the day before we received its final prices."""
    return {
        "id": 8,
        "hours": [12],
        "prices_known_from": "receipt",
        "prices_known_at": slot_of(day, at),
    }


def timetable_stop(**changes: object) -> dict[str, Any]:
    """A stop whose prices we read only later: that they were out in time is the market's rule."""
    timetable = {"prices_known_from": "timetable", "prices_known_at": None}
    return {"id": 8, "hours": [12], **timetable, **changes}


def row(
    number: int,
    day: str,
    model: Mapping[int, int],
    plan: Mapping[int, int],
    output: Mapping[int, int],
) -> Row:
    return {
        "plant": number,
        "day": day,
        "method": "invented-v1",
        "slot": slot_of(day),
        "issue": next(issues),
        "issued_at": "2099-06-30T23:00:00+03:00",
        "outages": [],
        "stops": [],
        "learned_settled": False,
        "weather_proven": True,
        "meter": SETTLED,
        "model": hours(model),
        "plan": hours(plan),
        "output": hours(output),
    }


def invented_rows() -> list[Row]:
    """The last day of May and all of June. Noon and 13:00 are in sunlight, midnight is not."""
    rows = [
        # 10 MW. May misses by 2 and 7 MWh against 3 and 0; June is exact, and 13:00 has no plan.
        row(1, MAY, {12: 6000, 13: 1000}, {12: 5000, 13: 8000}, {12: 8000, 13: 8000}),
        *(row(1, day, {12: 8000, 13: 1}, {12: 8000}, {12: 8000, 13: 9000}) for day in JUNE),
        # No plan at all.
        row(11, JUNE[-1], {12: 1000}, {}, {12: 1000}),
    ]
    for day in (MAY, *JUNE):
        for number in (2, 3, 4, 5):  # 20 MW, 1 and 2 MWh off; the night hour does not count.
            rows.append(
                row(number, day, {0: 0, 12: 9000}, {0: 20000, 12: 12000}, {0: 0, 12: 10000})
            )
        # 5 MW, both 1 MWh off: a tie.
        rows.append(row(6, day, {12: 3000}, {12: 5000}, {12: 4000}))
        for number in (7, 8, 9, 10):  # 5 MW, an hour without output stays in.
            rows.append(
                row(number, day, {12: 500, 13: 4000}, {12: 1000, 13: 4000}, {12: 0, 13: 4000})
            )
    return rows


AC_MW = {1: "10", **dict.fromkeys((2, 3, 4, 5), "20"), **dict.fromkeys(range(6, 12), "5")}


class Inputs:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.rows = invented_rows()
        self.first_day = {number: JUNE[-1] if number == 11 else MAY for number in AC_MW}
        self.ac_mw = dict(AC_MW)
        self.eic = {number: f"40W-INVENTED-{number:03}" for number in AC_MW}
        self.listed = [self.eic[number] for number in (1, 2, 3, 4, 5, 11)]
        self.title = "2099 NİHAİ YEK LİSTESİ"
        # Already the next day in Istanbul.
        self.exported_at = "2099-06-30T22:00:00+00:00"
        self.out = folder / "public.json"
        self.evidence = folder / "evidence.json"

    def run(self) -> dict[str, Any]:
        (self.folder / "export.json").write_text(
            json.dumps({"exported_at": self.exported_at, "days": self.rows})
        )
        with (self.folder / "roster.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["plant_id", "eic", "latitude", "longitude", "ac_mw", "first_day"])
            for number, ac_mw in self.ac_mw.items():
                writer.writerow([number, self.eic[number], 39, 35, ac_mw, self.first_day[number]])
        (self.folder / "excluded.csv").write_text(
            "stage,reason\ncandidate,a\ncandidate,b\noutside shortlist,c\n"
        )
        book = openpyxl.Workbook()
        sheet = book.worksheets[0]
        sheet.append([self.title])
        sheet.append(["No", "Lisans No", "ENTSO-E Kodu [1]"])
        for place, code in enumerate(self.listed, 1):
            sheet.append([place, f"L{place}", code])
        book.save(self.folder / "list.xlsx")
        paths = {"export": "export.json", "roster": "roster.csv", "excluded": "excluded.csv"}
        kgup_accuracy.main(
            [
                *(
                    part
                    for name, file in paths.items()
                    for part in (f"--{name}", f"{self.folder / file}")
                ),
                *("--yek-list", f"{self.folder / 'list.xlsx'}"),
                *("--evidence", f"{self.evidence}", "--out", f"{self.out}"),
            ]
        )
        published: dict[str, Any] = json.loads(self.out.read_text(encoding="utf-8"))
        return published


type Change = Callable[[Inputs], None]


@pytest.fixture
def inputs(tmp_path: Path) -> Inputs:
    return Inputs(tmp_path)


def test_figures_equal_the_case_counted_by_hand(inputs: Inputs) -> None:
    # Shares: plant 1 has 9 MWh / (2 h x 10 MW) = 0.45 in May, 0 in June and 9 / (32 x 10) =
    # 0.028125 over both, which no mean of the months gives; plants 2 to 5 have 1 / 20 = 0.05.
    entry = inputs.rows[0]
    entry["outages"], entry["stops"] = [7], [stop(MAY)]
    entry["learned_settled"], entry["weather_proven"] = True, False
    published = inputs.run()
    assert_daily_sums(published)
    days = published.pop("days")
    assert published == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert days == [
        {
            "day": MAY,
            "plants": 10,
            "output_wh": 76_000_000,
            "model_error_wh": 16_000_000,
            "plan_error_wh": 16_000_000,
        },
        *(
            {
                "day": day,
                "plants": 10,
                "output_wh": 68_000_000,
                "model_error_wh": 7_000_000,
                "plan_error_wh": 13_000_000,
            }
            for day in JUNE
        ),
    ]


def test_a_day_with_too_few_plants_cannot_be_published(inputs: Inputs) -> None:
    for entry in inputs.rows:
        if entry["day"] == JUNE[0] and entry["plant"] > 4:
            entry["plan"] = hours({})
    with pytest.raises(ValueError, match=r"fewer than five plants.*2099-06-01"):
        inputs.run()
    assert not inputs.out.exists()


def test_another_period_needs_no_change_of_code(inputs: Inputs) -> None:
    def earlier(day: str) -> str:
        return f"{date.fromisoformat(day) - timedelta(days=92)}"

    inputs.first_day = {number: earlier(day) for number, day in inputs.first_day.items()}
    for entry in inputs.rows:
        entry["day"] = earlier(entry["day"])
        entry["slot"] = slot_of(entry["day"], "12:20")
        entry["method"] = "invented-v2"
    published = inputs.run()
    assert [month["month"] for month in published["months"]] == ["2099-02", "2099-03"]
    assert published["method"] == "invented-v2"
    assert published["after_prices"] is False
    forecasts = json.loads(inputs.evidence.read_text())["forecasts"]
    assert forecasts["round"] == "12:20 of the day before"


@pytest.mark.parametrize(
    ("fact", "value", "shown"),
    [
        ("outages", [7], "recorded_outages"),
        ("stops", [stop(MAY)], "low_price_stops"),
        ("learned_settled", True, "learned_from_settled_output"),
        ("weather_proven", False, "weather_arrival_proven"),
    ],
)
def test_one_day_decides_what_the_page_must_say(
    inputs: Inputs, fact: str, value: object, shown: str
) -> None:
    facts = {
        "recorded_outages": False,
        "low_price_stops": False,
        "learned_from_settled_output": False,
        "weather_arrival_proven": True,
    }
    published = inputs.run()
    assert {name: published[name] for name in facts} == facts
    inputs.rows[0][fact] = value
    published = inputs.run()
    assert {name: published[name] for name in facts} == facts | {shown: not facts[shown]}


@pytest.mark.parametrize("known_at", ["14:00", "15:29"])
def test_a_stop_may_be_laid_on_a_forecast_with_older_weather(inputs: Inputs, known_at: str) -> None:
    every_slot("08:40")(inputs)
    inputs.rows[0]["stops"] = [stop(MAY, known_at)]
    published = inputs.run()
    assert published["low_price_stops"] is True
    assert published["after_prices"] is False


def test_a_stop_may_rest_on_the_timetable_of_the_market(inputs: Inputs) -> None:
    in_2026(inputs)
    inputs.rows[0]["stops"] = [timetable_stop(), stop("2026-05-31", "14:03")]
    assert inputs.run()["low_price_stops"] is True
    forecasts = json.loads(inputs.evidence.read_text())["forecasts"]
    assert forecasts["stop_prices_known_from"] == {"receipt": 1, "timetable": 1}


def test_gaps_are_counted_in_the_private_evidence_only(inputs: Inputs) -> None:
    published = inputs.run()
    evidence = json.loads(inputs.evidence.read_text())
    assert evidence["left_out"]["plan"] > evidence["left_out"]["model"] > 0
    assert evidence["never_compared"] == [11]
    assert evidence["days_in_the_dark"] == {}
    assert published["output_in_the_dark"] == {"plants": 0, "days": 0}
    assert not (evidence.keys() - {"plants"}) & published.keys()


def test_days_with_settled_output_in_the_dark_are_left_out_and_named(inputs: Inputs) -> None:
    # Plant 1 on May 31: dark 1/10 stays in; dark > 1/10 leaves out both forecast and plan.
    may = next(entry for entry in inputs.rows if (entry["plant"], entry["day"]) == (1, MAY))
    may["output"] = hours({0: 1600, 12: 7200, 13: 7200})
    at_limit = inputs.run()
    assert at_limit["output_in_the_dark"] == {"plants": 0, "days": 0}
    assert json.loads(inputs.evidence.read_text())["days_in_the_dark"] == {}

    # Shift plant 2's output on June 1 and June 2, and plant 7's on June 3, past a tenth in night.
    shifted = {(2, JUNE[0]), (2, JUNE[1]), (7, JUNE[2])}
    for entry in inputs.rows:
        if (entry["plant"], entry["day"]) in shifted:
            entry["output"] = hours({0: 2000, 12: 10000})
    published = inputs.run()
    evidence = json.loads(inputs.evidence.read_text())
    assert published["output_in_the_dark"] == {"plants": 2, "days": 3}
    assert evidence["days_in_the_dark"] == {"2": [JUNE[0], JUNE[1]], "7": [JUNE[2]]}
    assert_daily_sums(published)
    assert published["plant_days"] == at_limit["plant_days"] - 3
    # Plant 2's two days each had 10 MWh output, 1 MWh model error and 2 MWh plan error.
    assert published["total"]["yekdem"]["output_wh"] == (
        at_limit["total"]["yekdem"]["output_wh"] - 20_000_000
    )
    assert published["total"]["yekdem"]["model_error_wh"] == (
        at_limit["total"]["yekdem"]["model_error_wh"] - 2_000_000
    )
    assert published["total"]["yekdem"]["plan_error_wh"] == (
        at_limit["total"]["yekdem"]["plan_error_wh"] - 4_000_000
    )
    # Plant 7's June 2 had 4 MWh output, 0.5 MWh model error and 1 MWh plan error at 12:00/13:00.
    assert published["total"]["other"]["output_wh"] == (
        at_limit["total"]["other"]["output_wh"] - 4_000_000
    )
    assert published["total"]["other"]["model_error_wh"] == (
        at_limit["total"]["other"]["model_error_wh"] - 500_000
    )
    assert published["total"]["other"]["plan_error_wh"] == (
        at_limit["total"]["other"]["plan_error_wh"] - 1_000_000
    )


def test_provisional_output_in_the_dark_is_still_refused(inputs: Inputs) -> None:
    inputs.rows[0]["meter"] = "realtime_generation"
    inputs.rows[0]["output"] = hours({0: 5000, 12: 5000})
    with pytest.raises(ValueError, match="not settled"):
        inputs.run()


def test_dark_days_leaving_fewer_than_five_plants_in_a_month_are_refused(inputs: Inputs) -> None:
    for entry in inputs.rows:
        if entry["plant"] == 10 and entry["day"] in JUNE:
            entry["output"] = hours({0: 5000, 12: 5000})
    with pytest.raises(ValueError, match=r"fewer than five plants: other 2099-06: 4$"):
        inputs.run()


def test_the_same_input_gives_the_same_bytes(inputs: Inputs) -> None:
    inputs.run()
    first = inputs.out.read_bytes(), inputs.evidence.read_bytes()
    inputs.rows.reverse()
    inputs.run()
    assert (inputs.out.read_bytes(), json.loads(inputs.evidence.read_text())["plants"]) == (
        first[0],
        json.loads(first[1])["plants"],
    )


def test_a_month_of_four_plants_is_refused(inputs: Inputs) -> None:
    for entry in inputs.rows:
        if entry["plant"] == 10 and entry["day"] in JUNE:
            entry["plan"] = hours({})
    with pytest.raises(ValueError, match=r"fewer than five plants: other 2099-06: 4$"):
        inputs.run()
    assert not inputs.out.exists()
    assert not inputs.evidence.exists()


def test_everything_missing_is_named_at_once(inputs: Inputs) -> None:
    # Without plant 6, a tie, the model would be closer at every plant outside the list.
    inputs.rows = [
        entry
        for entry in inputs.rows
        if entry["plant"] != 6 and (entry["plant"], entry["day"]) != (2, JUNE[4])
    ]
    with pytest.raises(
        ValueError,
        match=r"plant 2 lacks 1 day from 2099-06-05; plant 6 lacks 31 days from 2099-05-31$",
    ):
        inputs.run()
    assert not inputs.out.exists()


def twice(inputs: Inputs) -> None:
    inputs.rows.append(inputs.rows[0])


def first_day(number: int, day: str) -> Change:
    def change(inputs: Inputs) -> None:
        inputs.first_day[number] = day

    return change


def without_may(inputs: Inputs) -> None:
    # The day on which the model of plant 1 was further off than its plan.
    inputs.rows = [entry for entry in inputs.rows if (entry["plant"], entry["day"]) != (1, MAY)]


def off_the_roster(inputs: Inputs) -> None:
    del inputs.ac_mw[1]


def fact(name: str, value: object) -> Change:
    def change(inputs: Inputs) -> None:
        inputs.rows[0][name] = value

    return change


def no_fact(name: str) -> Change:
    def change(inputs: Inputs) -> None:
        del inputs.rows[0][name]

    return change


def every_slot(at: str) -> Change:
    def change(inputs: Inputs) -> None:
        for entry in inputs.rows:
            entry["slot"] = slot_of(entry["day"], at)

    return change


def one_issue_twice(inputs: Inputs) -> None:
    inputs.rows[0]["issue"] = inputs.rows[1]["issue"]


def other_unit(inputs: Inputs) -> None:
    for entry in inputs.rows:
        if entry["plant"] == 1:
            entry["model"] = hours({12: 6})


def export_without_zone(inputs: Inputs) -> None:
    inputs.exported_at = "2099-06-30T22:00:00"


def ac_power(text: str) -> Change:
    def change(inputs: Inputs) -> None:
        inputs.ac_mw[1] = text

    return change


def same_code(inputs: Inputs) -> None:
    inputs.eic[2] = inputs.eic[1]


def listed_twice(inputs: Inputs) -> None:
    inputs.listed.append(inputs.listed[0])


def in_2026(inputs: Inputs) -> None:
    inputs.rows = json.loads(json.dumps(inputs.rows).replace("2099-", "2026-"))
    inputs.first_day = {
        number: day.replace("2099", "2026") for number, day in inputs.first_day.items()
    }
    inputs.title = inputs.title.replace("2099", "2026")
    inputs.exported_at = inputs.exported_at.replace("2099", "2026")


def other_year(inputs: Inputs) -> None:
    inputs.title = "2098 NİHAİ YEK LİSTESİ"


def other_list(inputs: Inputs) -> None:
    inputs.title = "2099 ÖN YEK LİSTESİ"


REFUSED: dict[str, tuple[Change, str]] = {
    "day twice": (twice, "twice"),
    "plant off the roster": (off_the_roster, "plant 1 is not on the roster"),
    "first day missing": (without_may, "plant 1 lacks 1 day from 2099-05-31"),
    "day before the first": (first_day(1, JUNE[0]), "plant 1 has days before 2099-06-01"),
    "roster without a first day": (first_day(1, ""), "plant 1 has no first day"),
    "begins after the export ends": (first_day(11, "2099-07-01"), "plant 11 lacks 1 day from"),
    "two methods": (fact("method", "invented-v0"), "mixed forecasts"),
    "no method": (no_fact("method"), "cannot be read: KeyError\\('method'"),
    "empty method": (fact("method", ""), "does not name its forecast"),
    "two rounds": (fact("slot", slot_of(MAY, "08:40")), "mixed forecasts"),
    "forecast of the day itself": (fact("slot", slot_of(JUNE[0])), "before the plan"),
    "round after the plan was due": (every_slot("15:30"), "before the plan"),
    "round without zone": (fact("slot", "2099-05-30T15:05:00"), "no time zone"),
    "export without zone": (export_without_zone, "no time zone"),
    "one forecast for two days": (one_issue_twice, "stands for two days"),
    "no word on outages": (fact("outages", None), "what its forecast knew"),
    "no word on stops": (fact("stops", None), "what its forecast knew"),
    "no word on learning": (fact("learned_settled", None), "what its forecast knew"),
    "stop at first prices": (fact("stops", [stop(MAY, "13:59")]), "prices of a stop on 2099-05-31"),
    "stop after the plan was due": (fact("stops", [stop(MAY, "15:30")]), "prices of a stop"),
    "stop from another day's prices": (fact("stops", [stop(JUNE[0])]), "prices of a stop"),
    "stop without the time of its prices": (fact("stops", [{"id": 8}]), "cannot be read"),
    "stop without the source of its prices": (
        fact("stops", [timetable_stop(prices_known_from=None)]),
        "how the prices of its day were known",
    ),
    "receipt without a time": (
        fact("stops", [timetable_stop(prices_known_from="receipt")]),
        "how the prices of its day were known",
    ),
    "timetable given as a receipt time": (
        fact("stops", [timetable_stop(prices_known_at=slot_of(MAY, "14:00"))]),
        "how the prices of its day were known",
    ),
    "timetable of 2027 or later": (
        fact("stops", [timetable_stop()]),
        "timetable does not prove the prices of a stop on 2099-05-31",
    ),
    "no word on weather": (fact("weather_proven", None), "what its forecast knew"),
    "weather fact missing": (no_fact("weather_proven"), "cannot be read"),
    "23 hours": (fact("model", [0] * 23), "24 hours"),
    "negative energy": (fact("model", hours({12: -6000})), "whole number"),
    "part of a kWh": (fact("model", [0.5] * 24), "whole number"),
    "MWh for kWh": (other_unit, "does not fit its AC power"),
    "provisional output": (fact("meter", "realtime_generation"), "not settled"),
    "zero AC": (ac_power("0"), "invalid AC power"),
    "AC not finite": (ac_power("NaN"), "invalid AC power"),
    "no AC": (ac_power(""), "no AC power"),
    "two plants of one code": (same_code, "ambiguous"),
    "code listed twice": (listed_twice, "ambiguous"),
    "list of another year": (other_year, "does not cover every day"),
    "preliminary list": (other_list, "not a final YEK list"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_malformed_input_is_refused(inputs: Inputs, case: str) -> None:
    change, reason = REFUSED[case]
    change(inputs)
    with pytest.raises(ValueError, match=reason):
        inputs.run()
    assert not inputs.out.exists()


def assert_daily_sums(published: Row) -> None:
    rows = published["days"]
    dates = [row["day"] for row in rows]
    assert dates == sorted(set(dates))
    assert sum(row["plants"] for row in rows) == published["plant_days"]
    energies = {"output_wh", "model_error_wh", "plan_error_wh"}
    for row in rows:
        assert row.keys() == energies | {"day", "plants"}
        assert row["plants"] >= kgup_accuracy.FEWEST_PLANTS
    for period in [published["total"], *published["months"]]:
        days = [row for row in rows if period["first_day"] <= row["day"] <= period["last_day"]]
        for key in energies:
            assert sum(row[key] for row in days) == period["yekdem"][key] + period["other"][key]


@pytest.mark.parametrize("path", [FIXTURE, *([PUBLISHED] if PUBLISHED.exists() else [])], ids=str)
def test_the_page_gets_aggregates_that_agree_with_each_other(path: Path) -> None:
    published = json.loads(path.read_text(encoding="utf-8"))
    total, months = published["total"], published["months"]
    if "days" in published:
        assert_daily_sums(published)
    assert published.keys() - {"days"} == {
        "calculated_on",
        "method",
        "after_prices",
        "low_price_stops",
        "learned_from_settled_output",
        "recorded_outages",
        "weather_arrival_proven",
        "yek_list_year",
        "plants_with_public_output",
        "output_in_the_dark",
        "total",
        "months",
        "plant_days",
        "daylight_hours",
    }
    dark = published["output_in_the_dark"]
    assert dark.keys() == {"plants", "days"}
    assert type(dark["plants"]) is int
    assert type(dark["days"]) is int
    assert 0 <= dark["plants"] <= published["plants_with_public_output"]
    assert (dark["plants"] == 0) == (dark["days"] == 0)
    assert dark["days"] >= dark["plants"]
    assert total.keys() == PERIOD
    assert all(month.keys() == PERIOD | {"month"} for month in months)
    assert [month["month"] for month in months] == sorted({month["month"] for month in months})
    days = [day for month in months for day in (month["first_day"], month["last_day"])]
    assert days == sorted(days)
    assert (total["first_day"], total["last_day"]) == (days[0], days[-1])
    assert days[-1] < published["calculated_on"]
    assert all(
        month["first_day"][:7] == month["last_day"][:7] == month["month"] for month in months
    )
    for group in ("yekdem", "other"):
        assert total[group].keys() == CELL | {"model_closer"}
        assert 0 <= total[group]["model_closer"] <= total[group]["plants"]
        for month in months:
            assert month[group].keys() == CELL
            assert month[group]["plants"] <= total[group]["plants"]
        for key in ("output_wh", "model_error_wh", "plan_error_wh"):
            assert sum(month[group][key] for month in months) == total[group][key]
        for period in (total, *months):
            assert period[group]["plants"] >= kgup_accuracy.FEWEST_PLANTS
            for key in ("model_error_shares", "plan_error_shares"):
                assert 0 < period[group][key] / period[group]["plants"] < 1
    plants = total["yekdem"]["plants"] + total["other"]["plants"]
    assert plants <= published["plants_with_public_output"]
    assert published["plant_days"] <= published["daylight_hours"] <= 24 * published["plant_days"]
