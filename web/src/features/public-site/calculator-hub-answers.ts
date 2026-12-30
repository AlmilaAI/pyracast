import { decimal, money } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import type { MarketRuleBook } from "@/lib/market-rules";
import {
    AC_CAP_MW,
    DEFAULT_CLOUD_DEPTH,
    DEFAULT_CLOUD_HOUR,
    DEFAULT_DC_AC_RATIO,
    evaluateClipping,
    formatLostEnergy,
    formatRatio,
} from "./instruments/clipping-lab/model";
import { noon, sampleDay } from "./instruments/day-range";
import { SAMPLE_HOURS, SAMPLE_PLANT } from "./instruments/forecast-file/model";
import { clock, hourSpan } from "./instruments/gates";
import { konyaDaylight } from "./instruments/kgup/daylight";
import { datedGates, type DatedGates } from "./instruments/kgup/model";
import { marketHours, marketSample } from "./instruments/market-days";
import {
    DEFAULT_INPUT as OUTAGE_DEFAULT,
    evaluateOutage,
    outageRules,
    type OutageEvaluation,
} from "./instruments/outage-ripple/model";
import {
    BASE_SOLAR_KW,
    DEFAULT_STATE as SELF_CONSUMPTION_DEFAULT,
    evaluateSelfConsumption,
    formatKwTr,
    formatWindow,
} from "./instruments/self-consumption/model";

const COST_PLAN_MWH = 10;
const COST_PRODUCED_MWH = 8;

function formatHubTl(amount: number): string {
    return Number.isInteger(amount) ? `${decimal(amount)} TL` : money(amount);
}

export type CostHubAnswer = {
    day: string;
    dateLabel: string;
    hourSpan: string;
    planMwh: number;
    soldMwh: number;
    producedMwh: number;
    missingMwh: number;
    dayAheadPrice: number;
    systemMarginalPrice: number;
    sourceTitle: string;
    priced: boolean;
    imbalanceLoss: number | null;
    kupstAmount: number | null;
    totalAmount: number | null;
    imbalanceText: string;
    kupstText: string;
    totalText: string;
    caseLine: string;
    priceLine: string;
};

export function hubCostAnswer(rules: MarketRuleBook | null): CostHubAnswer {
    const market = marketHours(sampleDay, noon, noon)[0]!;
    const dateLabel = formatDay("tr", sampleDay);
    const span = hourSpan(market.hour);
    const missingMwh = COST_PLAN_MWH - COST_PRODUCED_MWH;
    const deviation = rules
        ? kupstRules(rules, "licensed", false, sampleDay)
        : undefined;
    const settlement = rules
        ? imbalanceRules(rules, market.direction, sampleDay)
        : undefined;
    const hour = {
        ...market,
        planMwh: COST_PLAN_MWH,
        producedMwh: COST_PRODUCED_MWH,
    };
    const charge = deviation ? kupstOfHour(hour, deviation) : null;
    const imb = settlement
        ? imbalanceOfHour(
              { ...hour, soldMwh: COST_PLAN_MWH, inGroup: false },
              settlement,
          )
        : null;
    const imbalanceLoss = imb ? imb.netLoss : null;
    const kupstAmount = charge ? charge.amount : null;
    const totalAmount =
        imbalanceLoss !== null && kupstAmount !== null
            ? Number((imbalanceLoss + kupstAmount).toFixed(2))
            : null;
    return {
        day: sampleDay,
        dateLabel,
        hourSpan: span,
        planMwh: COST_PLAN_MWH,
        soldMwh: COST_PLAN_MWH,
        producedMwh: COST_PRODUCED_MWH,
        missingMwh,
        dayAheadPrice: market.dayAheadPrice,
        systemMarginalPrice: market.systemMarginalPrice,
        sourceTitle: marketSample.source.title,
        priced: totalAmount !== null,
        imbalanceLoss,
        kupstAmount,
        totalAmount,
        imbalanceText:
            imbalanceLoss !== null ? formatHubTl(imbalanceLoss) : "—",
        kupstText: kupstAmount !== null ? formatHubTl(kupstAmount) : "—",
        totalText: totalAmount !== null ? formatHubTl(totalAmount) : "—",
        caseLine: `Örnek: ${dateLabel}, ${span}. ${decimal(COST_PLAN_MWH)} MWh satıldı ve planlandı, ${decimal(COST_PRODUCED_MWH)} MWh üretildi.`,
        priceLine: `Gün öncesi fiyatı (PTF) ${decimal(market.dayAheadPrice)}, sistem fiyatı (SMF) ${decimal(market.systemMarginalPrice)} TL/MWh · Kaynak: ${marketSample.source.title}`,
    };
}

export function hubKgupGates(
    rules: MarketRuleBook | null,
    today: string,
): DatedGates {
    return rules ? datedGates(rules, today, konyaDaylight) : [];
}

export type OutageHubAnswer = { example: string; answer: string } & (
    | { available: false }
    | {
          available: true;
          hours: OutageEvaluation["hours"];
          firstSaleHour: number;
          deadlineMin: number;
          deadlineClock: string;
      }
);

export function hubOutageAnswer(
    rules: MarketRuleBook | null,
    today: string,
): OutageHubAnswer {
    const { startMin, lostMw } = OUTAGE_DEFAULT;
    const example = `${clock(startMin)}'te ${decimal(lostMw)} MW kayıp`;
    const resolved = rules && outageRules(rules, today);
    if (!resolved)
        return {
            available: false,
            example,
            answer: "Bu günün piyasa saatleri bilinmiyor.",
        };
    const { hours, firstSaleOpen } = evaluateOutage(OUTAGE_DEFAULT, resolved);
    const head = "Toplayıcıya hemen.";
    if (!firstSaleOpen) return { available: false, example, answer: head };
    const deadlineMin = firstSaleOpen.saleLimitMin;
    const deadlineClock = clock(deadlineMin);
    return {
        available: true,
        example,
        answer: `${head} ${firstSaleOpen.span} satışı için son ${deadlineClock}.`,
        hours,
        firstSaleHour: firstSaleOpen.hour,
        deadlineMin,
        deadlineClock,
    };
}

export type SelfConsumptionHubAnswer = {
    example: string;
    answer: string;
    solarKw: readonly number[];
    baseloadKw: number;
    loadKw: number;
    startHour: number;
    durationHours: number;
};

export function hubSelfConsumptionAnswer(): SelfConsumptionHubAnswer {
    const result = evaluateSelfConsumption(SELF_CONSUMPTION_DEFAULT);
    const startHour = result.optimal.bestStartHour;
    return {
        example: `${formatKwTr(result.input.loadKw)} yük, ${result.input.durationHours} saat`,
        answer: `${formatWindow(startHour, result.input.durationHours)} arasında`,
        solarKw: BASE_SOLAR_KW,
        baseloadKw: result.input.baseloadKw,
        loadKw: result.input.loadKw,
        startHour,
        durationHours: result.input.durationHours,
    };
}

export type ClippingHubAnswer = {
    example: string;
    answer: string;
    acCapMw: number;
    dcAcRatio: number;
    cloudDepthPct: number;
    cloudHour: number;
    clearDcSamples: readonly number[];
    cloudDcSamples: readonly number[];
    lostAcEnergyMwh: number;
};

export function hubClippingAnswer(): ClippingHubAnswer {
    const result = evaluateClipping(
        DEFAULT_DC_AC_RATIO,
        DEFAULT_CLOUD_DEPTH,
        DEFAULT_CLOUD_HOUR,
    );
    const zeroLoss =
        result.lostAcEnergyMwh === 0 && !result.hasSubHundredthLoss;
    return {
        example: `Panel/inverter oranı (DC/AC) ${formatRatio(result.dcAcRatio)}, %${result.cloudDepthPct} bulut`,
        answer: zeroLoss
            ? "Sayaçta kayıp 0 MWh"
            : `Sayaçta kayıp ${formatLostEnergy(result)}`,
        acCapMw: AC_CAP_MW,
        dcAcRatio: result.dcAcRatio,
        cloudDepthPct: result.cloudDepthPct,
        cloudHour: result.cloudHour,
        clearDcSamples: result.clearDcMw,
        cloudDcSamples: result.cloudDcMw,
        lostAcEnergyMwh: result.lostAcEnergyMwh,
    };
}

export type ForecastFileHubAnswer = {
    example: string;
    answer: string;
    dailyTotalLabelTr: string;
    rows: readonly { clock: string; formattedTr: string; ratio: number }[];
};

const SHEET_SAMPLE_HOURS = [8, 10, 12, 14, 16] as const;

export function hubForecastFileAnswer(): ForecastFileHubAnswer {
    const rows = SHEET_SAMPLE_HOURS.map((h) => {
        const row = SAMPLE_HOURS[h]!;
        const ratio =
            SAMPLE_PLANT.peakMwh > 0 && row.energyMwh !== null
                ? row.energyMwh / SAMPLE_PLANT.peakMwh
                : 0;
        return {
            clock: row.clock,
            formattedTr: row.formattedTr,
            ratio,
        };
    });
    return {
        example: `10 MW santral, 00:00–23:00 MWh sütunu`,
        answer: `${SAMPLE_HOURS.length} saat, ${SAMPLE_PLANT.dailyTotalLabelTr} MWh örnek`,
        dailyTotalLabelTr: SAMPLE_PLANT.dailyTotalLabelTr,
        rows,
    };
}
