"""The words and figures of a comparison as the reader gets them, in Turkish like every such mail.
The result is stored with the mail and never made again."""

from collections.abc import Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TypedDict

from django.utils import translation
from django.utils.formats import date_format, number_format

from pyracast.outreach.figures import Origin, Period, Verdict
from pyracast.outreach.pack_copy import KGUP_METHOD, MODEL_FORECAST_METHOD

_ORIGINS = {
    Origin.ISSUED: KGUP_METHOD,
    Origin.RECALCULATED: MODEL_FORECAST_METHOD,
}
_PLAN_SOURCE = "EPİAŞ Şeffaflık Platformu’ndan (ilk bildirim)."  # noqa: RUF001


def forecast_label(origin: Origin) -> str:
    return "KGÜP tahmini" if origin == Origin.ISSUED else "Model tahmini"


class Block(TypedDict):
    """One period; without errors where the title says why there are none."""

    title: str
    # Only where the two rows rest on different forecasts; else one sentence stands before both.
    origin: str
    plan: str
    forecast_label: str
    ours: str
    plan_width: int
    ours_width: int
    coverage: str
    later_outages: str
    # Where the title draws none, both errors stand in the same weight.
    no_conclusion: bool


class Statement(TypedDict):
    origin: str
    heading: str
    blocks: list[Block]
    source: str


def month_name(month: date) -> str:
    return date_format(month, "F Y")


def span_name(first: date, last: date) -> str:
    if first == last:
        return month_name(first)
    start = date_format(first, "F") if first.year == last.year else month_name(first)
    return f"{start} – {month_name(last)}"  # noqa: RUF001 -- Turkish copy.


_VERDICTS = {
    Verdict.CLOSER: "hatamız %{percent} daha az",  # noqa: RUF001 -- Turkish copy.
    Verdict.NO_CLEAR_DIFFERENCE: "belirgin bir fark yok",
    Verdict.FEW_DAYS: "hatamız %{percent} daha az, farkın çoğu birkaç günden geliyor",  # noqa: RUF001 -- Turkish copy.
    Verdict.NOT_LASTING: "hatamız %{percent} daha az, bazı dönemlerde bu fark yok",  # noqa: RUF001 -- Turkish copy.
    Verdict.PLAN_CLOSER: "KGÜP üretime bizden yakındı",  # noqa: RUF001 -- Turkish copy.
    Verdict.STOPPED: (
        "hesaba katılan {when} {what}, "  # noqa: RUF001 -- Turkish copy.
        "bu yüzden bir sonuç çıkarmıyoruz"  # noqa: RUF001 -- Turkish copy.
    ),
    Verdict.UNDECIDED: "bir sonuç için veri yeterli değil",
}
_NO_LEAD_BELOW = "hatamız %{percent} daha az, daha uzun dönem aşağıda"  # noqa: RUF001 -- Turkish copy.


def _what_stopped(period: Period) -> str:
    sizes_known = {out.share is not None for out in period.stops}
    if sizes_known == {True, False}:
        part = "kurulu gücün en az %10’u veya büyüklüğü bilinmeyen bir bölümü"  # noqa: RUF001 -- Turkish copy.
        return f"{part} durdu ya da kısıtlandı"  # noqa: RUF001 -- Turkish copy.
    if sizes_known == {False}:
        return "büyüklüğü bilinmeyen bir kesinti ya da kısıtlama vardı"  # noqa: RUF001 -- Turkish copy.
    return "kurulu gücün en az %10’u durdu ya da kısıtlandı"  # noqa: RUF001 -- Turkish copy.


def _when_stopped(period: Period) -> str:
    counted, stopped = len(period.counted), len(period.stops)
    if stopped == counted:
        return "saatlerin tamamında"  # noqa: RUF001 -- Turkish copy.
    return f"{_number(counted)} saatin {_number(stopped)} saatinde"


def verdict_text(period: Period, *, no_lead_below: bool = False) -> str:
    """A lead that does not last says so, or points to the longer period below that shows it."""
    points_below = no_lead_below and period.verdict == Verdict.NOT_LASTING
    return (_NO_LEAD_BELOW if points_below else _VERDICTS[period.verdict]).format(
        percent=period.percent,
        when=_when_stopped(period),
        what=_what_stopped(period),
    )


def shown_errors(period: Period) -> tuple[Decimal, Decimal]:
    """The plan's error and ours in MWh; a small plant's in whole kWh."""
    errors = period.mean_plan_error, period.mean_error
    quantum = Decimal("0.01") if max(errors) >= 1 else Decimal("0.001")
    plan, ours = (error.quantize(quantum, rounding=ROUND_HALF_UP) for error in errors)
    return plan, ours


def _number(value: Decimal | int) -> str:
    places = 0 if isinstance(value, int) else -int(value.as_tuple().exponent)
    return number_format(value, places, use_l10n=True, force_grouping=True)


def coverage_text(period: Period) -> str:
    counted, hours = len(period.counted), len(period.hours)
    if counted == hours:
        return f"{period.days} günün, {_number(hours)} saatin tamamı"  # noqa: RUF001 -- Turkish copy.
    return (
        f"{period.days} günden {period.counted_days} gün, "
        f"{_number(hours)} saatten {_number(counted)} saat"
    )


def _day_spans(days: Sequence[date]) -> str:
    spans: list[list[date]] = []
    for day in days:
        if spans and day - spans[-1][-1] == timedelta(days=1):
            spans[-1].append(day)
        else:
            spans.append([day])
    return ", ".join(
        date_format(span[0], "j F")
        if len(span) == 1
        else f"{date_format(span[0], 'j F')} – {date_format(span[-1], 'j F')}"  # noqa: RUF001 -- Turkish copy.
        for span in spans
    )


def _later_outages(period: Period) -> str:
    if not (days := period.later_outages):
        return ""
    return f"Bu günlerin hesabına sonradan kaydedilen bir arıza girdi: {_day_spans(days)}."  # noqa: RUF001 -- Turkish copy.


def _block(period: Period, largest: Decimal, *, with_origin: bool, no_lead_below: bool) -> Block:
    plan, ours = shown_errors(period)

    def width(error: Decimal) -> int:
        return max(1, round(100 * error / largest)) if largest else 1

    return Block(
        title=(
            f"{span_name(period.first, period.last)}: "
            f"{verdict_text(period, no_lead_below=no_lead_below)}"
        ),
        origin=_ORIGINS[period.origin] if with_origin else "",
        plan=f"{_number(plan)} MWh",
        forecast_label=forecast_label(period.origin),
        ours=f"{_number(ours)} MWh",
        plan_width=width(plan),
        ours_width=width(ours),
        coverage=coverage_text(period),
        later_outages=_later_outages(period),
        no_conclusion=period.verdict in (Verdict.STOPPED, Verdict.UNDECIDED),
    )


def _block_without_errors(period: Period) -> Block:
    span = span_name(period.first, period.last)
    return Block(
        title=f"{span}: üretim saatleri güneşe uymadığı için hesaplanmadı",  # noqa: RUF001 -- Turkish copy.
        origin="",
        plan="",
        forecast_label=forecast_label(period.origin),
        ours="",
        plan_width=0,
        ours_width=0,
        coverage="",
        later_outages="",
        no_conclusion=True,
    )


def shown_periods(chosen: Period, longest: Period) -> list[Period]:
    return [chosen, longest] if longest.span != chosen.span and longest.comparable else [chosen]


def write_statement(plant_name: str, chosen: Period, longest: Period, *, public: bool) -> Statement:
    periods = shown_periods(chosen, longest)
    apart = len({period.origin for period in periods}) > 1
    largest = max(error for period in periods for error in shown_errors(period))
    with translation.override("tr"):
        blocks = [
            _block(period, largest, with_origin=apart, no_lead_below=periods[-1].errors.lead <= 0)
            for period in periods
        ]
        if longest.span != chosen.span and longest.clock_doubted:
            blocks.append(_block_without_errors(longest))
        return Statement(
            origin="" if apart else _ORIGINS[chosen.origin],
            heading=f"{plant_name}, gündüz saatlerinde ortalama mutlak hata:",
            blocks=blocks,
            source=f"Üretim ve KGÜP, {_PLAN_SOURCE}"
            if public
            else f"Üretim, uzlaştırma sayacınızdan; KGÜP, {_PLAN_SOURCE}",  # noqa: RUF001 -- Turkish copy.
        )
