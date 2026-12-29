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
    STATIC_CLEAR_SKY,
    evaluateClipping,
    formatLostEnergy,
    formatRatio,
} from "./instruments/clipping-lab/model";
import { noon, sampleDay } from "./instruments/day-range";
import { SAMPLE_HOURS, SAMPLE_PLANT } from "./instruments/forecast-file/model";
import { clock, hourSpan } from "./instruments/gates";
import { datedGates, type DatedGates } from "./instruments/kgup/model";
import { marketHours, marketSample } from "./instruments/market-days";
import {
    DEFAULT_INPUT as OUTAGE_DEFAULT,
    evaluateOutage,
    outageRules,
    type OutageRules,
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
        caseLine: `Örnek: ${dateLabel}, ${span}. ${decimal(COST_PLAN_MWH)} MWh planlandı ve satıldı, ${decimal(COST_PRODUCED_MWH)} MWh üretildi.`,
        priceLine: `PTF ${decimal(market.dayAheadPrice)}, SMF ${decimal(market.systemMarginalPrice)} TL/MWh · Kaynak: ${marketSample.source.title}`,
    };
}

export function hubKgupGates(
    rules: MarketRuleBook | null,
    today: string,
): DatedGates {
    return rules ? datedGates(rules, today) : [];
}

type OutageHubHour = {
    hour: number;
    preFaultMw: number;
    remainingMw: number;
    affected: boolean;
};

export type OutageHubAnswer = {
    available: boolean;
    example: string;
    answer: string;
    deadlineClock: string | null;
    deadlineHour: number | null;
    daylightHours: readonly OutageHubHour[];
};

const FALLBACK_OUTAGE_RULES: Omit<OutageRules, "day" | "dbpInForce"> = {
    offersMin: 12 * 60 + 30,
    planMin: 15 * 60 + 30,
    intradayOpenMin: 18 * 60,
    intradayGate: 60,
    planGate: 30,
    dbpWindowMin: 60,
    dbpPlantMw: 30,
    dbpPortfolioMw: 50,
    dbpStartDay: "2027-01-01",
};

export function hubOutageAnswer(
    rules: MarketRuleBook | null,
    today: string,
): OutageHubAnswer {
    const resolved = rules ? outageRules(rules, today) : null;
    const evaluation = evaluateOutage(
        OUTAGE_DEFAULT,
        resolved ?? {
            ...FALLBACK_OUTAGE_RULES,
            day: today,
            dbpInForce: today >= "2027-01-01",
        },
    );
    const example = `${clock(evaluation.startMin)}'te ${decimal(evaluation.lostMw)} MW kayıp`;
    const count = evaluation.hours.length;
    const daylightHours: OutageHubHour[] = evaluation.hours.map((item, idx) => {
        const shape = Math.sin((Math.PI * (idx + 0.5)) / count);
        const preFaultMw = Number((40 * (0.16 + 0.84 * shape)).toFixed(1));
        const remainingMw = item.affected
            ? Number((preFaultMw * 0.75).toFixed(1))
            : preFaultMw;
        return {
            hour: item.hour,
            preFaultMw,
            remainingMw,
            affected: item.affected,
        };
    });
    if (!resolved) {
        return {
            available: false,
            example,
            answer: "Bu günün piyasa saatleri bilinmiyor.",
            deadlineClock: null,
            deadlineHour: null,
            daylightHours,
        };
    }
    const firstSale = evaluation.firstSaleOpen;
    const deadlineMin = firstSale ? firstSale.saleLimitMin : null;
    const deadlineClock = deadlineMin !== null ? clock(deadlineMin) : null;
    const head =
        evaluation.seller === "aggregator"
            ? "Toplayıcıya hemen."
            : `DBP son ${evaluation.dbpDeadlineText}.`;
    const tail =
        firstSale && deadlineClock
            ? ` ${firstSale.span} satışı için son ${deadlineClock}.`
            : "";
    return {
        available: true,
        example,
        answer: `${head}${tail}`,
        deadlineClock,
        deadlineHour: deadlineMin !== null ? deadlineMin / 60 : null,
        daylightHours,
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
    const startHour = result.optimal?.bestStartHour ?? result.input.startHour;
    return {
        example: `${formatKwTr(result.input.loadKw)}, ${result.input.durationHours} saat`,
        answer: result.optimal
            ? `${formatWindow(startHour, result.input.durationHours)} arasında`
            : "—",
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
    const base = STATIC_CLEAR_SKY[result.dcAcRatio];
    const depth = result.cloudDepthPct / 100;
    const clearDcSamples = base.clearDcMw;
    const cloudDcSamples = clearDcSamples.map((dc, index) => {
        const hour = 6 + index * 0.25;
        const dist = Math.abs(hour - result.cloudHour);
        const atten =
            dist < 1 && result.cloudDepthPct > 0
                ? depth * 0.5 * (1 + Math.cos(Math.PI * dist))
                : 0;
        return Number((dc * (1 - atten)).toFixed(3));
    });
    const zeroLoss =
        result.lostAcEnergyMwh === 0 && !result.hasSubHundredthLoss;
    return {
        example: `DC/AC ${formatRatio(result.dcAcRatio)}, %${result.cloudDepthPct} bulut`,
        answer: zeroLoss
            ? "Sayaçta kayıp 0 MWh"
            : `Sayaçta kayıp ${formatLostEnergy(result)}`,
        acCapMw: AC_CAP_MW,
        dcAcRatio: result.dcAcRatio,
        cloudDepthPct: result.cloudDepthPct,
        cloudHour: result.cloudHour,
        clearDcSamples,
        cloudDcSamples,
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
        example: `${SAMPLE_HOURS.length} saatlik MWh sütunu, ${SAMPLE_PLANT.dailyTotalLabelTr} MWh toplam`,
        answer: `${SAMPLE_HOURS.length} saat, doğrudan şablonunuza`,
        dailyTotalLabelTr: SAMPLE_PLANT.dailyTotalLabelTr,
        rows,
    };
}
