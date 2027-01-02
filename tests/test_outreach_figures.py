from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook

from pyracast.outreach.comparison_table import comparison_table
from pyracast.outreach.comparisons import reason_text
from pyracast.outreach.evidence import closed_months, next_to_close
from pyracast.outreach.figures import (
    Figures,
    Hour,
    LeftOut,
    Month,
    Origin,
    PowerOut,
    Reason,
    Verdict,
    compare,
)
from pyracast.outreach.moved_output import stands_an_hour_off
from pyracast.outreach.statement import shown_periods, span_name, verdict_text, write_statement
from tests.support.domain import NOW
from tests.support.figures import Change, month

PLANT = "Örnek GES"


def firsts(count: int, last: int = 11) -> list[date]:
    return [date(2026, last - count + 1 + index, 1) for index in range(count)]


def alone(chosen: Month) -> Figures:
    """The month after others that let it pass."""
    return compare([*(month(first) for first in (date(2026, 9, 1), date(2026, 10, 1))), chosen])


NOVEMBER = date(2026, 11, 1)


def without_output(day_from: int) -> Change:
    return lambda hour: replace(hour, production=None) if hour.day.day >= day_from else hour


def without_plan(day_from: int) -> Change:
    return lambda hour: replace(hour, plan=None) if hour.day.day >= day_from else hour


def wrong_reading(day_from: int) -> Change:
    return lambda hour: (
        replace(hour, unusable=LeftOut.WRONG_READING) if hour.day.day >= day_from else hour
    )


A_TENTH = PowerOut(Decimal(12), Decimal("0.1"))
STOPPED = (
    "In more than 2% of the hours at least 10% of the installed capacity, or a part of "
    "unknown size, was stopped or limited."
)


def stopped_from(day: int, out: PowerOut, last: PowerOut | None = None) -> Change:
    """`last` is what was out on the 30th."""

    def stopped(hour: Hour) -> Hour:
        if hour.day.day < day:
            return hour
        return replace(hour, power_out=last if last and hour.day.day == 30 else out)

    return stopped


def lead_of_days(good_days: int) -> Change:
    """Clearly ahead on the first days of the month, and as far off as the plan on the others."""
    return lambda hour: replace(
        hour, forecast=Decimal(20) if hour.day.day <= good_days else Decimal(16)
    )


def gone(hour: Hour) -> Hour:
    return replace(hour, production=None)


def test_a_clear_month_counts_every_hour() -> None:
    period = compare([month(first) for first in firsts(3)]).month
    assert (period.reason, period.verdict, period.percent) == (None, Verdict.CLOSER, 25)
    assert (period.mean_plan_error, period.mean_error) == (Decimal(4), Decimal(3))
    assert (period.days, period.counted_days, len(period.counted)) == (30, 30, 300)


@pytest.mark.parametrize(
    ("chosen", "reason"),
    [
        pytest.param(month(NOVEMBER, "3.6"), None, id="10 percent"),
        pytest.param(month(NOVEMBER, "3.604"), Reason.SMALL, id="9.9 percent"),
        pytest.param(month(NOVEMBER, "4"), Reason.SMALL, id="the same error"),
        pytest.param(month(NOVEMBER, "4", plan="3.6"), Reason.PLAN_CLOSER, id="plan closer"),
        pytest.param(month(NOVEMBER, "0", plan="0"), Reason.SMALL, id="no error at all"),
        pytest.param(
            month(NOVEMBER, days=27, change=without_output(26)), None, id="25 days, 92 percent"
        ),
        pytest.param(
            month(NOVEMBER, days=26, change=without_output(25)), Reason.MISSING, id="24 days"
        ),
        pytest.param(
            month(NOVEMBER, days=30, change=without_output(27)),
            Reason.MISSING,
            id="26 days, 87 percent",
        ),
        pytest.param(
            month(NOVEMBER, change=lambda h: replace(h, plan=None)), Reason.NO_PLAN, id="no plan"
        ),
        pytest.param(
            month(NOVEMBER, change=lambda h: replace(h, unusable=LeftOut.CLOCK)),
            Reason.CLOCK,
            id="shifted clock",
        ),
    ],
)
def test_each_border_of_the_rule(chosen: Month, reason: Reason | None) -> None:
    assert alone(chosen).month.reason == reason


@pytest.mark.parametrize(("stopped", "reason"), [(6, None), (7, Reason.STOPPED)])
def test_two_percent_of_the_hours_may_be_stops(stopped: int, reason: Reason | None) -> None:
    whole = month(NOVEMBER)
    hours = [
        replace(hour, power_out=PowerOut() if index < stopped else None)
        for index, hour in enumerate(whole.hours)
    ]
    assert alone(replace(whole, hours=tuple(hours))).month.reason == reason


@pytest.mark.parametrize(
    ("share", "reason"),
    [("0.099", None), ("0.1", Reason.STOPPED), ("1", Reason.STOPPED), (None, Reason.STOPPED)],
)
def test_a_stop_takes_a_tenth_of_the_power(share: str | None, reason: Reason | None) -> None:
    out = PowerOut(share=None if share is None else Decimal(share))
    chosen = month(NOVEMBER, change=lambda hour: replace(hour, power_out=out))
    assert alone(chosen).month.reason == reason


def bell(hour: int, day: int = 1) -> Decimal:
    """Output with its middle at 9 UTC, higher or lower by the day."""
    return Decimal(max(0, 36 - 4 * (hour - 9) ** 2)) * (1 + day % 3)


@pytest.mark.parametrize("late", [-1, 1])
@pytest.mark.parametrize(
    ("days", "off"), [(range(1, 31), True), (range(12, 17), True), (range(12, 14), False)]
)
def test_output_an_hour_off_lies_nearer_to_plan_and_forecast_once_moved(
    late: int, days: range, *, off: bool
) -> None:
    def at_its_hour(hour: Hour) -> Hour:
        right, day = bell(hour.start.hour, hour.day.day), hour.day.day
        read = bell(hour.start.hour - late, day) if day in days else right
        return replace(hour, production=read, plan=right + 2, forecast=right + 1)

    hours = month(NOVEMBER, change=at_its_hour).hours
    output = {hour.start: float(hour.production or 0) for hour in hours}
    assert stands_an_hour_off(hours, output) == off
    forecast_alone = [replace(hour, plan=hour.production) for hour in hours]
    assert not stands_an_hour_off(forecast_alone, output)


@pytest.mark.parametrize(("good_days", "reason"), [(3, Reason.FEW_DAYS), (4, None)])
def test_the_lead_must_outlast_its_three_best_days(good_days: int, reason: Reason | None) -> None:
    chosen = month(NOVEMBER, change=lead_of_days(good_days))
    assert alone(chosen).month.reason == reason


def test_a_lead_that_does_not_last_is_no_lead() -> None:
    behind_since_may = [*(month(first, "6") for first in firsts(6, last=10)), month(NOVEMBER)]
    assert compare(behind_since_may).month.reason == Reason.NOT_LASTING
    behind_for_a_quarter = [
        *(month(first, "1") for first in firsts(4, last=8)),
        month(date(2026, 9, 1), "6"),
        month(date(2026, 10, 1), "6"),
        month(NOVEMBER),
    ]
    compared = compare(behind_for_a_quarter)
    assert compared.month.reason == Reason.NOT_LASTING
    assert compared.month.verdict == Verdict.NOT_LASTING
    lead = f"hatamız %{compared.month.percent} daha az, "  # noqa: RUF001 -- Turkish copy.
    assert verdict_text(compared.month) == f"{lead}bazı dönemlerde bu fark yok"  # noqa: RUF001 -- Turkish copy.


@pytest.mark.parametrize(
    ("plan_error", "told"),
    [("6", "daha uzun dönem aşağıda"), ("1", "bazı dönemlerde bu fark yok")],  # noqa: RUF001 -- Turkish copy.
    ids=["no lead over the longer period", "only a quarter without a lead"],
)
def test_a_lead_that_does_not_last_points_only_to_a_longer_period_that_shows_it(
    plan_error: str, told: str
) -> None:
    compared = compare(
        [
            *(month(first, plan_error) for first in firsts(4, last=8)),
            month(date(2026, 9, 1), "6"),
            month(date(2026, 10, 1), "6"),
            month(NOVEMBER),
        ]
    )
    chosen, longest = compared.month, compared.longest
    assert chosen.reason == Reason.NOT_LASTING
    first, *below = write_statement(PLANT, chosen, longest, public=True)["blocks"]
    assert first["title"].endswith(f"hatamız %{chosen.percent} daha az, {told}")  # noqa: RUF001 -- Turkish copy.
    assert len(below) == 1
    assert (longest.errors.lead <= 0) is (plan_error == "6")


def issued(first: date, days: int = 30, *, began_inside: bool = False) -> Month:
    return month(first, days=days, origin=Origin.ISSUED, began_inside=began_inside)


def from_day(day: int) -> Change:
    return lambda hour: replace(hour, forecast=None) if hour.day.day < day else hour


def test_a_month_in_which_the_forecasts_began_gives_way_to_the_one_before() -> None:
    december = replace(
        month(date(2026, 12, 1), days=31, change=from_day(26)),
        origin=Origin.ISSUED,
        began_inside=True,
    )
    compared = compare([*(month(first) for first in firsts(7)), december])
    assert compared.month.first == NOVEMBER
    assert compared.month.reason is None

    january = issued(date(2027, 1, 1), 31)
    later = compare([*(month(first) for first in firsts(7)), december, january])
    assert (later.month.first, later.month.origin) == (january.first, Origin.ISSUED)
    assert later.month.reason is None
    assert later.quarter.reason == Reason.TWO_ORIGINS
    assert not later.quarter.may_be_sent(to_a_user=True)
    assert (later.longest.last, later.longest.origin) == (NOVEMBER, Origin.RECALCULATED)


def test_the_live_plants_december_leaves_out_its_first_two_days() -> None:
    december = replace(
        month(date(2026, 12, 1), days=31, change=from_day(3)),
        origin=Origin.ISSUED,
        began_inside=True,
    )
    period = compare([*(month(first) for first in firsts(7)), december]).month
    assert (period.first, period.reason) == (december.first, None)
    assert (period.days, period.counted_days, len(period.counted)) == (31, 29, 290)
    assert period.largest_gap == (LeftOut.NO_FORECAST, 2)


def test_three_issued_months_take_over_the_second_row() -> None:
    months = [
        month(NOVEMBER),
        *(issued(date(2027, first, 1), days) for first, days in ((1, 31), (2, 28), (3, 31))),
    ]
    longest = compare(months).longest
    assert (longest.first, longest.origin) == (date(2027, 1, 1), Origin.ISSUED)


def test_the_months_before_a_young_plant_do_not_count_against_it() -> None:
    empty = [month(first, change=without_output(1)) for first in firsts(3, last=8)]
    compared = compare([*empty, *(month(first) for first in firsts(3))])
    assert (compared.longest.first, compared.longest.reason) == (date(2026, 9, 1), None)


def test_one_short_month_is_not_made_up_by_the_others() -> None:
    short = month(NOVEMBER, days=26, change=without_output(25))
    for months in (
        [month(date(2026, 9, 1)), month(date(2026, 10, 1), days=31), short],
        [
            month(date(2026, 9, 1)),
            month(date(2026, 10, 1), days=31),
            month(NOVEMBER, days=26, change=without_plan(25)),
        ],
    ):
        quarter = compare(months).quarter
        assert quarter.counted_days >= 75
        assert quarter.reason == Reason.MISSING
        assert not quarter.may_be_sent(to_a_user=False)


def test_the_longest_period_begins_with_the_first_full_month() -> None:
    begun = month(date(2026, 8, 1), days=31, change=lambda h: h if h.day.day > 15 else gone(h))
    compared = compare([begun, *(month(first) for first in firsts(3))])
    assert (compared.longest.first, compared.longest.reason) == (date(2026, 9, 1), None)


def test_a_period_with_a_shifted_clock_shows_its_reason_and_no_errors() -> None:
    shifted = month(date(2026, 8, 1), change=lambda h: replace(h, unusable=LeftOut.CLOCK))
    compared = compare([shifted, *(month(first) for first in firsts(3))])
    longest = compared.longest
    assert (longest.reason, bool(longest.counted)) == (Reason.CLOCK, True)
    assert not longest.may_be_sent(to_a_user=True)
    assert shown_periods(compared.month, longest) == [compared.month]
    statement = write_statement(PLANT, compared.month, longest, public=True)
    chosen, second = statement["blocks"]
    assert chosen["plan"] == "4,00 MWh"
    assert second["title"].startswith("Ağustos – Kasım 2026: üretim saatleri güneşe")  # noqa: RUF001 -- Turkish copy.
    assert (second["plan"], second["ours"], second["coverage"]) == ("", "", "")


def test_a_reader_who_uses_us_gets_every_verdict_and_a_stranger_only_a_lead() -> None:
    lost = alone(month(NOVEMBER, "4", plan="3")).month
    assert lost.verdict == Verdict.PLAN_CLOSER
    assert lost.may_be_sent(to_a_user=True)
    assert not lost.may_be_sent(to_a_user=False)


@pytest.mark.parametrize(
    ("today", "last", "count"),
    [
        (date(2026, 12, 24), date(2026, 11, 1), 7),
        (date(2027, 1, 4), date(2026, 11, 1), 7),
        (date(2027, 1, 5), date(2026, 12, 1), 8),
        (date(2027, 9, 30), date(2027, 8, 1), 12),
    ],
)
def test_a_month_closes_on_the_fifth(today: date, last: date, count: int) -> None:
    closed = closed_months(today)
    assert (closed[-1], len(closed)) == (last, count)
    assert next_to_close(today)[0] == (last + timedelta(days=31)).replace(day=1)


def test_the_next_month_and_its_day_are_named() -> None:
    assert next_to_close(date(2026, 12, 24)) == (date(2026, 12, 1), date(2027, 1, 5))
    assert next_to_close(date(2027, 1, 4)) == (date(2026, 12, 1), date(2027, 1, 5))


def test_the_words_and_figures_come_from_the_period() -> None:
    months = [month(first) for first in firsts(6, last=10)]
    chosen = month(NOVEMBER, change=without_output(29))
    compared = compare([*months, replace(chosen, later_outages=(date(2026, 11, 3),))])
    statement = write_statement(PLANT, compared.month, compared.longest, public=True)
    assert statement["heading"].startswith("Örnek GES, gündüz saatlerinde")
    first, second = statement["blocks"]
    assert first["title"] == "Kasım 2026: hatamız %25 daha az"  # noqa: RUF001 -- Turkish copy.
    assert (first["plan"], first["ours"]) == ("4,00 MWh", "3,00 MWh")
    assert (first["plan_width"], first["ours_width"]) == (100, 75)
    assert first["coverage"] == "30 günden 28 gün, 300 saatten 280 saat"
    assert "3 Kasım" in first["later_outages"]  # noqa: RUF001 -- Turkish copy.
    assert second["title"].startswith("Mayıs – Kasım 2026: ")  # noqa: RUF001 -- Turkish copy.
    assert (
        statement["origin"] == "Modelimiz o gün çalışsaydı ne tahmin ederdi? "  # noqa: RUF001 -- Turkish copy.
        "Bir gün önceki hava tahminleriyle hesaplandı."  # noqa: RUF001 -- Turkish copy.
    )
    assert "EPİAŞ" in statement["source"]


def test_an_issued_month_says_so_beside_recalculated_ones() -> None:
    compared = compare([*(month(first) for first in firsts(7)), issued(date(2027, 1, 1), 31)])
    statement = write_statement(PLANT, compared.month, compared.longest, public=False)
    assert statement["origin"] == ""
    ours, recalculated = statement["blocks"]
    assert "saat 15:30'dan önce" in ours["origin"]
    assert (
        recalculated["origin"] == "Modelimiz o gün çalışsaydı ne tahmin ederdi? "  # noqa: RUF001 -- Turkish copy.
        "Bir gün önceki hava tahminleriyle hesaplandı."  # noqa: RUF001 -- Turkish copy.
    )
    assert "uzlaştırma" in statement["source"]  # noqa: RUF001 -- Turkish copy.


def test_a_small_plants_errors_keep_whole_kilowatt_hours() -> None:
    compared = compare([month(first, "0.0315", plan="0.0420") for first in firsts(3)])
    (block, *_) = write_statement(PLANT, compared.month, compared.longest, public=True)["blocks"]
    assert (block["plan"], block["ours"]) == ("0,042 MWh", "0,032 MWh")


def test_a_period_over_new_year_names_both_years() -> None:
    assert span_name(date(2026, 12, 1), date(2027, 2, 1)) == "December 2026 – February 2027"  # noqa: RUF001 -- An en dash.


@pytest.mark.parametrize(
    ("chosen", "reason", "verdict"),
    [
        (month(NOVEMBER), "", "hatamız %25 daha az"),  # noqa: RUF001 -- Turkish copy.
        (
            month(NOVEMBER, "3.8"),
            "There is no clear difference in this period.",
            "belirgin bir fark yok",
        ),
        (month(NOVEMBER, "0", plan="0"), "There is no clear difference in this period.", ""),
        (
            month(NOVEMBER, "4", plan="3"),
            "The KGÜP was closer to the production than we were.",
            "KGÜP üretime bizden yakındı",  # noqa: RUF001 -- Turkish copy.
        ),
        (
            month(NOVEMBER, change=lead_of_days(3)),
            "The lead comes from only a few days.",
            "daha az, farkın çoğu birkaç günden geliyor",  # noqa: RUF001 -- Turkish copy.
        ),
        (
            month(NOVEMBER, change=stopped_from(28, A_TENTH)),
            STOPPED,
            "hesaba katılan 300 saatin 30 saatinde kurulu gücün en az %10’u durdu "  # noqa: RUF001 -- Turkish copy.
            "ya da kısıtlandı, bu yüzden bir sonuç çıkarmıyoruz",  # noqa: RUF001 -- Turkish copy.
        ),
        (
            month(NOVEMBER, change=stopped_from(28, PowerOut())),
            STOPPED,
            "hesaba katılan 300 saatin 30 saatinde büyüklüğü bilinmeyen bir kesinti "  # noqa: RUF001 -- Turkish copy.
            "ya da kısıtlama vardı, bu yüzden bir sonuç çıkarmıyoruz",  # noqa: RUF001 -- Turkish copy.
        ),
        (
            month(NOVEMBER, change=stopped_from(28, A_TENTH, last=PowerOut())),
            STOPPED,
            "hesaba katılan 300 saatin 30 saatinde kurulu gücün en az %10’u veya büyüklüğü "  # noqa: RUF001 -- Turkish copy.
            "bilinmeyen bir bölümü durdu ya da kısıtlandı, bu yüzden bir sonuç çıkarmıyoruz",  # noqa: RUF001 -- Turkish copy.
        ),
        (
            month(NOVEMBER, change=stopped_from(1, A_TENTH)),
            STOPPED,
            "hesaba katılan saatlerin tamamında kurulu gücün en az %10’u durdu ",  # noqa: RUF001 -- Turkish copy.
        ),
        (
            month(NOVEMBER, change=without_output(20)),
            "Production data is missing on 11 of 30 days.",
            "bir sonuç için veri yeterli değil",
        ),
        (
            month(NOVEMBER, change=without_plan(20)),
            "KGÜP (production plan) is missing on 11 of 30 days.",
            "bir sonuç için veri yeterli değil",
        ),
        (
            month(NOVEMBER, change=wrong_reading(20)),
            "Production readings are wrong on 11 of 30 days.",
            "bir sonuç için veri yeterli değil",
        ),
    ],
)
def test_the_operator_reads_the_reason_and_the_company_the_verdict(
    chosen: Month, reason: str, verdict: str
) -> None:
    period = alone(chosen).month
    assert reason_text(period) == reason
    assert verdict in verdict_text(period)


def test_a_plant_without_any_data_keeps_every_month() -> None:
    empty = [month(first, change=without_output(1)) for first in firsts(7)]
    assert len(compare(empty).longest.months) == 7


def test_days_of_a_later_outage_are_written_as_spans() -> None:
    days = (date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 8))
    compared = compare([month(first) for first in firsts(3)])
    period = replace(compared.month, months=(replace(month(NOVEMBER), later_outages=days),))
    (block, *_) = write_statement(PLANT, period, period, public=True)["blocks"]
    assert block["later_outages"].endswith("3 Kasım – 4 Kasım, 8 Kasım.")  # noqa: RUF001 -- Turkish copy.


def test_the_table_names_no_method() -> None:
    table = comparison_table(PLANT, [alone(month(NOVEMBER)).month], NOW, public=True)

    summary_sheet = load_workbook(BytesIO(table))["Özet"]
    assert [cell.value for cell in summary_sheet[1]] == ["Bilgi", "Değer"]
    summary = summary_sheet.iter_rows(min_row=2, max_col=1, values_only=True)
    assert [label for (label,) in summary] == [
        "Santral",
        "Dönem",
        "Hesaba katılan",  # noqa: RUF001 -- Turkish copy.
        "Ortalama saatlik hata, KGÜP (MWh)",
        "Ortalama saatlik hata, Model tahmini (MWh)",
        "Model tahmini",
        "Hata",
        "Üretim",
        "KGÜP",
        "Verinin okunduğu zaman",
    ]


def test_mixed_workbook_labels_each_hour_with_its_own_forecast_source() -> None:
    january = issued(date(2027, 1, 1), 31)
    recalculated = [month(first) for first in firsts(7)]
    figures = compare([*recalculated, january])
    periods = shown_periods(figures.month, figures.longest)
    table = comparison_table(PLANT, periods, NOW, public=False)
    sheet = load_workbook(BytesIO(table))["Saatler"]
    header, *rows = sheet.values
    assert header[3] == "Tahmin (MWh)"
    assert header[-1] == "Tahminin türü"
    assert [row[-1] for row in rows] == [
        *["Model tahmini"] * sum(len(m.hours) for m in recalculated),
        *["KGÜP tahmini"] * len(january.hours),
    ]
