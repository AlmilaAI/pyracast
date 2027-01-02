# ruff: noqa: RUF001
"""XLS1 summary and hourly workbooks for Evidence Pack and CFO Trial Approval Pack."""

from collections.abc import Sequence
from datetime import UTC
from decimal import Decimal

from pyracast.outreach.departure import local
from pyracast.outreach.pack_copy import (
    ANNUAL_ENERGY_LABELS,
    COST_BASIS_TEXT,
    ERROR_COST_CAVEAT,
    FIRST_KGUP_PLAN_SOURCE,
    FORECAST_NOTE,
    FORECAST_ORIGIN_LABELS,
    LEFT_OUT_LABELS,
    METER_STATUS_LABELS,
    MODEL_FORECAST_METHOD,
    NON_BINDING_PRICE_NOTE,
    TIMEZONE_LABEL,
    format_tr_period,
    seasonality_warning,
    settlement_review_sentence,
    vat_note,
)
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    CostScenarioTotals,
    CostSummary,
    EvidencePack,
    MeterStatus,
    PackHour,
    TrialPack,
)
from pyracast.plants.report_identity import slug_part
from pyracast.xlsx import (
    CellValue,
    Column,
    ColumnKind,
    FactRow,
    FactsSheet,
    TableSheet,
    Workbook,
    day,
    integer,
    moment,
    number,
    render,
    text,
)

_ENERGY_DECIMALS = 3
_TL_DECIMALS = 2

_HOUR_COLUMNS = (
    Column("Saat başı", ColumnKind.MOMENT),
    Column("Üretim (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("KGÜP (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("KGÜP tahmini (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("KGÜP hatası (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("Tahmin hatası (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("Hesaba katılmadı", ColumnKind.TEXT),
    Column("Devre dışı panel gücü (MWp)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("Ölçümün durumu", ColumnKind.TEXT),
    Column("Tahminin türü", ColumnKind.TEXT),
)


def evidence_pack_filename(pack: EvidencePack) -> str:
    stem = slug_part(pack.plant_name, fallback="santral")
    return f"pyracast-{stem}-kanit-{pack.first_day:%Y%m%d}-{pack.last_day:%Y%m%d}.xlsx"


def trial_pack_filename(pack: TrialPack) -> str:
    stem = slug_part(pack.plant_name, fallback="santral")
    return f"pyracast-{stem}-deneme-{pack.first_day:%Y%m%d}-{pack.last_day:%Y%m%d}.xlsx"


def _cost_facts(costs: CostSummary) -> list[FactRow]:
    if not costs.eligible or costs.forecast is None or costs.plan is None:
        return [
            FactRow("Tahmini hata maliyeti", text("Bu dönem için hesaplanamadı")),
        ]
    is_partial = costs.priced_hours < costs.total_paired_hours
    fc_label = (
        "Ara toplam, KGÜP tahmini (TL)"
        if is_partial
        else "Tahmini hata maliyeti, KGÜP tahmini (TL)"
    )
    plan_label = "Ara toplam, KGÜP (TL)" if is_partial else "Tahmini hata maliyeti, KGÜP (TL)"
    delta_label = "Tahmini hata maliyeti farkı (TL)"

    def marked(label: str, *scenarios: CostScenarioTotals) -> str:
        if any(scenario.imbalance_open for scenario in scenarios):
            return label.replace("(TL)", "(TL, kesinleşmedi)")
        return label

    rows: list[FactRow] = [
        FactRow("Maliyeti hesaplanan saat", integer(costs.priced_hours)),
        FactRow(
            "Maliyeti hesaplanamayan saat", integer(costs.total_paired_hours - costs.priced_hours)
        ),
        FactRow(
            marked("Dengesizlik, KGÜP tahmini (TL)", costs.forecast),
            number(costs.forecast.imbalance_tl, decimals=_TL_DECIMALS),
        ),
        FactRow(
            marked("Dengesizlik, KGÜP (TL)", costs.plan),
            number(costs.plan.imbalance_tl, decimals=_TL_DECIMALS),
        ),
        FactRow(
            "Sapma bedeli, KGÜP tahmini (TL)",
            number(costs.forecast.kupst_tl, decimals=_TL_DECIMALS),
        ),
        FactRow("Sapma bedeli, KGÜP (TL)", number(costs.plan.kupst_tl, decimals=_TL_DECIMALS)),
        FactRow(
            marked(fc_label, costs.forecast), number(costs.forecast.total_tl, decimals=_TL_DECIMALS)
        ),
        FactRow(marked(plan_label, costs.plan), number(costs.plan.total_tl, decimals=_TL_DECIMALS)),
        FactRow(
            marked(delta_label, costs.forecast, costs.plan),
            number(costs.delta_tl, decimals=_TL_DECIMALS),
        ),
        FactRow("KGÜP tahmini − KGÜP", text(COST_BASIS_TEXT)),
        FactRow("Hesabın dayanağı", text(ERROR_COST_CAVEAT)),
    ]
    if costs.any_rate_not_final:
        rows.append(FactRow("Piyasa oranları", text("Henüz kesinleşmedi")))
    return rows


def _hour_row(hour: PackHour) -> tuple[CellValue, ...]:
    plan_err: Decimal | None = (
        abs(hour.plan_mwh - hour.actual_mwh)
        if hour.paired_with_plan and hour.plan_mwh is not None and hour.actual_mwh is not None
        else None
    )
    fc_err: Decimal | None = (
        abs(hour.forecast_mwh - hour.actual_mwh)
        if hour.paired_forecast_only
        and hour.forecast_mwh is not None
        and hour.actual_mwh is not None
        else None
    )
    power_out: CellValue
    if hour.power_out_mwp is not None:
        power_out = number(hour.power_out_mwp, decimals=_ENERGY_DECIMALS)
    elif hour.power_out_unknown:
        power_out = text("Bilinmiyor")
    else:
        power_out = number(None, decimals=_ENERGY_DECIMALS)
    reason_text = (
        LEFT_OUT_LABELS.get(hour.left_out_reason, hour.left_out_reason)
        if hour.left_out_reason is not None
        else None
    )
    meter_text = METER_STATUS_LABELS[hour.meter_status] if hour.meter_status is not None else None
    return (
        moment(local(hour.start.astimezone(UTC))),
        number(hour.actual_mwh, decimals=_ENERGY_DECIMALS),
        number(hour.plan_mwh, decimals=_ENERGY_DECIMALS),
        number(hour.forecast_mwh, decimals=_ENERGY_DECIMALS),
        number(plan_err, decimals=_ENERGY_DECIMALS),
        number(fc_err, decimals=_ENERGY_DECIMALS),
        text(reason_text),
        power_out,
        text(meter_text),
        text(FORECAST_ORIGIN_LABELS[hour.forecast_origin]),
    )


def _hours_sheet(hours: Sequence[PackHour]) -> TableSheet:
    return TableSheet(
        name="Saatler",
        columns=_HOUR_COLUMNS,
        rows=(_hour_row(hour) for hour in hours),
        freeze_columns=1,
        auto_filter=True,
    )


def evidence_pack_workbook(pack: EvidencePack) -> bytes:
    facts: list[FactRow] = [
        FactRow("Santral", text(pack.plant_name)),
        FactRow("Dönem", text(format_tr_period(pack.first_day, pack.last_day))),
        FactRow("Saat dilimi", text(TIMEZONE_LABEL)),
        FactRow("Verinin okunduğu zaman", moment(local(pack.generated_at))),
        FactRow("Karşılaştırılan gün", integer(pack.coverage.paired_days)),
        FactRow("Karşılaştırılan saat", integer(pack.coverage.paired_hours)),
        FactRow("Beklenen gündüz saati", integer(pack.coverage.expected_hours)),
        FactRow(
            "Karşılaştırılan saatlerin oranı (%)",
            number(pack.coverage.coverage_percent, decimals=1),
        ),
        FactRow(
            "Ortalama saatlik hata, KGÜP tahmini (MWh)",
            number(pack.forecast_mae_mwh, decimals=_ENERGY_DECIMALS),
        ),
        FactRow(
            "Ortalama saatlik hata, KGÜP (MWh)",
            number(pack.kgup_mae_mwh, decimals=_ENERGY_DECIMALS),
        ),
        FactRow(
            "Hata",
            text("Saatlik üretim ile KGÜP tahmini veya KGÜP arasındaki farkın mutlak değeri"),
        ),
        FactRow("Ölçümün durumu", text(METER_STATUS_LABELS[pack.provenance.meter_status])),
        FactRow(
            "Üretim",
            text(
                "EPİAŞ Şeffaflık Platformu, gerçek zamanlı üretim"
                if pack.provenance.meter_status == MeterStatus.REALTIME_PROVISIONAL
                else "EPİAŞ Şeffaflık Platformu, uzlaştırmaya esas veriş miktarı (UEVM)"
            ),
        ),
        FactRow("KGÜP", text(FIRST_KGUP_PLAN_SOURCE)),
        FactRow("Model tahmini olan gün sayısı", integer(pack.provenance.recalculated_days)),
        *(
            (FactRow("Model tahmini", text(MODEL_FORECAST_METHOD)),)
            if pack.provenance.recalculated_days > 0
            else ()
        ),
        FactRow("Yöntem", text(FORECAST_NOTE)),
        *_cost_facts(pack.costs),
    ]
    summary = FactsSheet(name="Özet", header=("Bilgi", "Değer"), facts=tuple(facts))
    return render(Workbook(sheets=(summary, _hours_sheet(pack.hours)), constant_memory=True))


def trial_pack_workbook(pack: TrialPack) -> bytes:
    be = pack.breakeven
    tr = pack.trial_run
    facts: list[FactRow] = [
        FactRow("Santral", text(pack.plant_name)),
        FactRow("Dönem", text(format_tr_period(pack.first_day, pack.last_day))),
        FactRow("Saat dilimi", text(TIMEZONE_LABEL)),
        FactRow("Verinin okunduğu zaman", moment(local(pack.generated_at))),
        FactRow("Yıllık ücret (TL)", number(be.annual_price_tl, decimals=_TL_DECIMALS)),
        FactRow("KDV", text(vat_note(be.vat_included))),
        FactRow("Santral gücü (MWe)", number(be.capacity_ac_mw, decimals=_ENERGY_DECIMALS)),
        FactRow("Panel gücü (MWp)", number(be.capacity_dc_mw, decimals=_ENERGY_DECIMALS)),
        FactRow("Güç bilgisinin kaynağı", text(be.capacity_source)),
        FactRow("Yıllık üretim (MWh)", number(be.annual_energy_mwh, decimals=_ENERGY_DECIMALS)),
        FactRow("Yıllık üretimin kaynağı", text(ANNUAL_ENERGY_LABELS[be.energy_source])),
        FactRow("Başabaş noktası (TL/MWh)", number(be.breakeven_tl_per_mwh, decimals=_TL_DECIMALS)),
        FactRow("Ücretin niteliği", text(NON_BINDING_PRICE_NOTE)),
    ]
    if be.energy_source == AnnualEnergySource.ANNUALIZED_MEASURED_PERIOD and be.measured_days:
        facts.append(FactRow("Mevsimlerin etkisi", text(seasonality_warning(be.measured_days))))
    if be.energy_source == AnnualEnergySource.CAPACITY_YIELD and be.yield_mwh_per_mw is not None:
        yield_label = (
            "Yıllık verim (MWh/MWe)" if be.yield_basis == "ac" else "Yıllık verim (MWh/MWp)"
        )
        facts.append(FactRow(yield_label, number(be.yield_mwh_per_mw, decimals=_TL_DECIMALS)))
        facts.append(FactRow("Verim bilgisinin kaynağı", text(be.yield_source)))

    facts += [
        FactRow("Tahmin beklenen gün", integer(tr.expected_days)),
        FactRow("Zamanında (gün)", integer(tr.on_time_days)),
        *((FactRow("Geç (gün)", integer(tr.late_days)),) if tr.late_days else ()),
        *(
            (FactRow("Kullanılabilir tahmin yok (gün)", integer(tr.missed_days)),)
            if tr.missed_days
            else ()
        ),
        *(
            (
                FactRow("Model tahmini olan gün sayısı", integer(tr.recalculated_days)),
                FactRow("Model tahmini", text(MODEL_FORECAST_METHOD)),
            )
            if tr.recalculated_days > 0
            else ()
        ),
        FactRow("Bildirilen duruş (saat)", integer(tr.declared_stop_hours)),
        FactRow("Karşılaştırılan saat", integer(tr.paired_hours)),
        FactRow("Beklenen gündüz saati", integer(tr.expected_hours)),
        FactRow(
            "Ortalama saatlik hata, KGÜP tahmini (MWh)",
            number(tr.forecast_mae_mwh, decimals=_ENERGY_DECIMALS),
        ),
    ]
    if tr.paired_plan_hours:
        facts += [
            FactRow("KGÜP", text(FIRST_KGUP_PLAN_SOURCE)),
            FactRow("KGÜP ile karşılaştırılan saat", integer(tr.paired_plan_hours)),
            FactRow(
                "Aynı saatlerde ortalama hata, KGÜP tahmini (MWh)",
                number(tr.paired_forecast_mae_mwh, decimals=_ENERGY_DECIMALS),
            ),
            FactRow(
                "Aynı saatlerde ortalama hata, KGÜP (MWh)",
                number(tr.kgup_mae_mwh, decimals=_ENERGY_DECIMALS),
            ),
        ]
    facts += [
        FactRow(
            "Hatanın en yüksek olduğu gün",
            day(tr.worst_day.day) if tr.worst_day is not None else text(None),
        ),
        FactRow(
            "O günkü ortalama hata (MWh)",
            number(
                tr.worst_day.forecast_mae_mwh if tr.worst_day is not None else None,
                decimals=_ENERGY_DECIMALS,
            ),
        ),
        FactRow("Ön bildirim için son gün", day(pack.settlement.preliminary_due)),
        FactRow("Nihai bildirim günü", day(pack.settlement.final_due)),
        FactRow("İnceleme günü", day(pack.settlement.review_on)),
        FactRow("Doğrulama durumu", text(METER_STATUS_LABELS[pack.provenance.meter_status])),
        FactRow(
            "Uzlaştırma verisinin son okunduğu zaman",
            moment(local(pack.provenance.meter_last_read_at))
            if pack.provenance.meter_last_read_at is not None
            else text(None),
        ),
        FactRow("Denemenin kapanışı", text(settlement_review_sentence(pack.settlement.review_on))),
        FactRow("Yöntem", text(FORECAST_NOTE)),
        *_cost_facts(pack.costs),
    ]
    summary = FactsSheet(name="Özet", header=("Bilgi", "Değer"), facts=tuple(facts))
    return render(Workbook(sheets=(summary, _hours_sheet(pack.hours)), constant_memory=True))
