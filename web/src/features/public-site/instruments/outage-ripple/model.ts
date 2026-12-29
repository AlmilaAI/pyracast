import { decimal } from "@/lib/content/figures";
import { formatDay, shiftDay } from "@/lib/format/time";
import { ruleOnOrAfter, type MarketRuleBook } from "@/lib/market-rules";
import {
    readNumber,
    type NumberProblem,
} from "@/features/public-site/number-input";
import { clock, gatesOf, hourSpan, sunHours } from "../gates";

export type Seller = "aggregator" | "own";
type GateState = "sale_and_plan" | "plan_only" | "closed";
type MwProblem = NumberProblem | "nonPositive" | "tooLarge";

const MAX_LOSS_MW = 5000;
export const DRAG_STEP_MIN = 5;

const DAY_MINUTES = 24 * 60;
const DEFAULT_DBP_START_DAY = "2027-01-01";

export const MW_PROBLEMS: Record<MwProblem, string> = {
    missing: "Değer girin.",
    notANumber: "Sayı girin.",
    dotUnclear:
        "Nokta binlik mi ondalık mı belli değil. Binlik ayırıcı koymadan, ondalığı virgülle yazın.",
    nonPositive: "Sıfırdan büyük bir değer girin.",
    tooLarge: "En fazla 5.000 MW girilebilir.",
};

export const TIME_PROBLEM = "Saati 10:05 gibi yazın.";

export type OutageRules = {
    day: string;
    offersMin: number;
    planMin: number;
    intradayOpenMin: number;
    intradayGate: number;
    planGate: number;
    dbpWindowMin: number;
    dbpPlantMw: number;
    dbpPortfolioMw: number;
    dbpStartDay: string;
    dbpInForce: boolean;
};

export type OutageInput = {
    seller: Seller;
    lostMw: number;
    startMin: number;
    returnClockMin: number;
    isExample: boolean;
};

export const DEFAULT_INPUT: OutageInput = {
    seller: "aggregator",
    lostMw: 10,
    startMin: 10 * 60 + 5,
    returnClockMin: 14 * 60 + 5,
    isExample: true,
};

export type SunnyHour = {
    hour: number;
    span: string;
    affected: boolean;
    saleLimitMin: number;
    planLimitMin: number;
    saleClosed: boolean;
    planClosed: boolean;
    state: GateState;
};

export type OutageEvaluation = {
    day: string;
    seller: Seller;
    lostMw: number;
    startMin: number;
    returnClockMin: number;
    returnNextDay: boolean;
    endMin: number;
    durationMin: number;
    isExample: boolean;
    dbpInForce: boolean;
    dbpDeadlineMin: number;
    dbpDeadlineNextDay: boolean;
    dbpDeadlineText: string;
    meetsPlantThreshold: boolean;
    hours: readonly SunnyHour[];
    affectedHours: readonly SunnyHour[];
    saleAndPlanHours: readonly SunnyHour[];
    planOnlyHours: readonly SunnyHour[];
    closedHours: readonly SunnyHour[];
    firstSaleOpen: SunnyHour | null;
    hasTodaySun: boolean;
    hasTomorrowSun: boolean;
    hasAnySun: boolean;
    headline: string;
    dbpLine: string;
    ownNotes: readonly string[];
    saleLine: string | null;
    tomorrowLine: string | null;
    assumptionLine: string;
    messageText: string;
};

export function outageRules(
    rules: MarketRuleBook,
    day: string,
): OutageRules | null {
    const gates = gatesOf(rules, day);
    if (!gates) return null;
    const reportRule = ruleOnOrAfter(rules, "dbp.reportWindow", day);
    const plantRule = ruleOnOrAfter(rules, "dbp.plantThreshold", day);
    const portfolioRule = ruleOnOrAfter(rules, "dbp.portfolioThreshold", day);
    const dbpWindowMin = reportRule
        ? reportRule.unit === "hours"
            ? reportRule.value * 60
            : reportRule.value
        : 60;
    const dbpStartDay = reportRule?.validFrom ?? DEFAULT_DBP_START_DAY;
    return {
        day,
        offersMin: gates.offers + DAY_MINUTES,
        planMin: gates.plan + DAY_MINUTES,
        intradayOpenMin: gates.intradayOpen + DAY_MINUTES,
        intradayGate: gates.intradayGate,
        planGate: gates.planGate,
        dbpWindowMin,
        dbpPlantMw: plantRule?.value ?? 30,
        dbpPortfolioMw: portfolioRule?.value ?? 50,
        dbpStartDay,
        dbpInForce: day >= dbpStartDay,
    };
}

export function readLossMw(
    text: string,
): { value: number } | { problem: MwProblem } {
    const read = readNumber(text);
    if ("problem" in read) return read;
    if (read.value <= 0) return { problem: "nonPositive" };
    if (read.value > MAX_LOSS_MW) return { problem: "tooLarge" };
    return { value: read.value };
}

export function parseClock(text: string): number | null {
    const trimmed = text.trim();
    if (!trimmed) return null;
    const sep = /^(\d{1,2})[:.](\d{2})$/.exec(trimmed);
    if (sep) {
        const hour = Number(sep[1]);
        const minute = Number(sep[2]);
        return hour <= 23 && minute <= 59 ? hour * 60 + minute : null;
    }
    if (!/^\d{1,4}$/.test(trimmed)) return null;
    let hour: number;
    let minute: number;
    if (trimmed.length <= 2) {
        hour = Number(trimmed);
        minute = 0;
    } else if (trimmed.length === 3) {
        hour = Number(trimmed.slice(0, 1));
        minute = Number(trimmed.slice(1));
    } else {
        hour = Number(trimmed.slice(0, 2));
        minute = Number(trimmed.slice(2));
    }
    return hour <= 23 && minute <= 59 ? hour * 60 + minute : null;
}

function clampMinute(value: number): number {
    if (!Number.isFinite(value)) return 0;
    const rounded = Math.round(value);
    return ((rounded % DAY_MINUTES) + DAY_MINUTES) % DAY_MINUTES;
}

function tomorrowLineOf(
    rules: OutageRules,
    startMin: number,
    reachesTomorrow: boolean,
): string | null {
    if (!reachesTomorrow) return null;
    const offersClock = clock(rules.offersMin);
    const planClock = clock(rules.planMin);
    const intradayOpenClock = clock(rules.intradayOpenMin);
    if (startMin < rules.offersMin) {
        return `Arıza yarına sarkıyor: yarının teklifini (son ${offersClock}), EAK ve KGÜP'ünü (son ${planClock}) kalan güce göre verin.`;
    }
    if (startMin < rules.planMin) {
        return `Arıza yarına sarkıyor: yarının teklifi kapandı; EAK ve KGÜP'ü kalan güce göre verin (son ${planClock}), satışı GİP açılınca (${intradayOpenClock}) düzeltin.`;
    }
    if (startMin < rules.intradayOpenMin) {
        return `Arıza yarına sarkıyor: yarının teklifi ve ilk planı kapandı; KGÜP'ü güncelleyin, satışı GİP açılınca (${intradayOpenClock}) düzeltin.`;
    }
    return "Arıza yarına sarkıyor: yarının teklifi ve ilk planı kapandı; yarının satışını GİP'te, planını KGÜP'te güncelleyin.";
}

function buildMessage(params: {
    day: string;
    seller: Seller;
    lostMw: number;
    startMin: number;
    returnClockMin: number;
    returnNextDay: boolean;
    isExample: boolean;
    dbpInForce: boolean;
    dbpDeadlineText: string;
    meetsPlantThreshold: boolean;
    saleAndPlanHours: readonly SunnyHour[];
    planOnlyHours: readonly SunnyHour[];
    closedHours: readonly SunnyHour[];
    hasAnySun: boolean;
    tomorrowLine: string | null;
}): string {
    const {
        day,
        seller,
        lostMw,
        startMin,
        returnClockMin,
        returnNextDay,
        isExample,
        dbpInForce,
        dbpDeadlineText,
        meetsPlantThreshold,
        saleAndPlanHours,
        planOnlyHours,
        closedHours,
        hasAnySun,
        tomorrowLine,
    } = params;
    const startDate = formatDay("tr", day);
    const returnDate = formatDay("tr", returnNextDay ? shiftDay(day, 1) : day);
    const dbpNote = dbpInForce ? "" : " (1 Ocak 2027'de başlar)";
    const dbpLine =
        seller === "aggregator"
            ? meetsPlantThreshold
                ? `DBP: son ${dbpDeadlineText}${dbpNote}`
                : `DBP: gerekiyorsa son ${dbpDeadlineText}${dbpNote}`
            : meetsPlantThreshold
              ? `DBP girişi: son ${dbpDeadlineText}${dbpNote}`
              : `DBP girişi: gerekiyorsa son ${dbpDeadlineText}${dbpNote}`;

    const lines: string[] = [];
    if (isExample) lines.push("ÖRNEK");
    lines.push(seller === "aggregator" ? "Arıza bildirimi" : "Arıza bilgisi");
    lines.push("Santral: [adını yazın]");
    lines.push(`Kayıp güç: ${decimal(lostMw)} MW`);
    lines.push(`Başlangıç: ${startDate} ${clock(startMin)}`);
    lines.push(`Beklenen dönüş: ${returnDate} ${clock(returnClockMin)}`);
    lines.push("Neden: [yazın]");

    if (!hasAnySun) {
        lines.push("Bu saatlerde güneş yok; satış ve plan değişmez.");
    } else {
        if (saleAndPlanHours.length > 0) {
            lines.push(
                `Satış düzeltmesi açık: ${saleAndPlanHours
                    .map((h) => `${h.span} (son ${clock(h.saleLimitMin)})`)
                    .join(", ")}`,
            );
        }
        if (planOnlyHours.length > 0) {
            lines.push(
                `Yalnız plan açık: ${planOnlyHours
                    .map((h) => `${h.span} (son ${clock(h.planLimitMin)})`)
                    .join(", ")}`,
            );
        }
        if (closedHours.length > 0) {
            lines.push(`Kapandı: ${closedHours.map((h) => h.span).join(", ")}`);
        }
    }
    if (tomorrowLine) lines.push(tomorrowLine);
    lines.push(dbpLine);
    lines.push("Dönüş saati veya güç değişirse yeniden yazacağız.");
    return lines.join("\n");
}

export function evaluateOutage(
    input: OutageInput,
    rules: OutageRules,
): OutageEvaluation {
    const startMin = clampMinute(input.startMin);
    const returnClockMin = clampMinute(input.returnClockMin);
    const returnNextDay = returnClockMin <= startMin;
    const endMin = returnNextDay
        ? returnClockMin + DAY_MINUTES
        : returnClockMin;
    const durationMin = endMin - startMin;

    const dbpDeadlineMin = startMin + rules.dbpWindowMin;
    const dbpDeadlineNextDay = dbpDeadlineMin >= DAY_MINUTES;
    const dbpDeadlineText = dbpDeadlineNextDay
        ? `${clock(dbpDeadlineMin)} (ertesi gün)`
        : clock(dbpDeadlineMin);
    const meetsPlantThreshold = input.lostMw >= rules.dbpPlantMw;

    const sunny = sunHours(rules.day);
    const hours: SunnyHour[] = sunny.map((hour) => {
        const hourStart = hour * 60;
        const hourEnd = hourStart + 60;
        const overlap = Math.max(
            0,
            Math.min(hourEnd, endMin) - Math.max(hourStart, startMin),
        );
        const saleLimitMin = hourStart - rules.intradayGate;
        const planLimitMin = hourStart - rules.planGate;
        const saleClosed = startMin >= saleLimitMin;
        const planClosed = startMin >= planLimitMin;
        const state: GateState = !saleClosed
            ? "sale_and_plan"
            : !planClosed
              ? "plan_only"
              : "closed";
        return {
            hour,
            span: hourSpan(hour),
            affected: overlap > 0,
            saleLimitMin,
            planLimitMin,
            saleClosed,
            planClosed,
            state,
        };
    });

    const affectedHours = hours.filter((h) => h.affected);
    const saleAndPlanHours = affectedHours.filter(
        (h) => h.state === "sale_and_plan",
    );
    const planOnlyHours = affectedHours.filter((h) => h.state === "plan_only");
    const closedHours = affectedHours.filter((h) => h.state === "closed");
    const firstSaleOpen = saleAndPlanHours[0] ?? null;

    const tomorrowSunny = sunHours(shiftDay(rules.day, 1));
    const hasTodaySun = affectedHours.length > 0;
    const hasTomorrowSun =
        returnNextDay &&
        tomorrowSunny.some((hour) => hour * 60 < returnClockMin);
    const hasAnySun = hasTodaySun || hasTomorrowSun;

    const startSuffix = rules.dbpInForce ? "" : " 1 Ocak 2027'de başlar.";

    let headline: string;
    let dbpLine: string;
    if (input.seller === "aggregator") {
        headline = "Toplayıcınıza hemen bildirin.";
        dbpLine = meetsPlantThreshold
            ? `DBP açıklamasını toplayıcı yapar, son ${dbpDeadlineText}.${startSuffix}`
            : `Portföydeki kayıp ${decimal(rules.dbpPortfolioMw)} MW'a ulaşırsa veya olay fiyatı etkileyebilecekse toplayıcı DBP'de açıklar, son ${dbpDeadlineText}.${startSuffix}`;
    } else if (meetsPlantThreshold) {
        headline = `DBP'ye girin, son ${dbpDeadlineText}.`;
        dbpLine = `Kayıp MW, başlangıç, beklenen dönüş ve neden. Gece ve tatilde de geçerli.${startSuffix}`;
    } else {
        headline = "DBP eşiğinin altında.";
        dbpLine = `Olay fiyatı önemli ölçüde etkileyebilecekse yine açıklayın, son ${dbpDeadlineText}.${startSuffix}`;
    }

    const ownNotes: readonly string[] =
        input.seller === "own"
            ? [
                  meetsPlantThreshold
                      ? "Açıklamadan önce işlem yapmayın; geri alım muafiyeti için dayanağa bakın."
                      : "Açıklama gerekiyorsa önce açıklayın, sonra işlem yapın.",
                  "İletime bağlıysanız zorunlu kaybı TEİAŞ'a da bildirin.",
              ]
            : [];

    const saleLine = !hasAnySun
        ? "Bu saatlerde güneş yok; satış ve plan değişmez."
        : firstSaleOpen
          ? `Satışı düzeltilebilen ilk saat ${firstSaleOpen.span}, son ${clock(firstSaleOpen.saleLimitMin)}.`
          : hasTodaySun
            ? "Bugün satışı düzeltilebilecek saat kalmadı."
            : null;

    const tomorrowLine = tomorrowLineOf(rules, startMin, hasTomorrowSun);
    const assumptionLine = `GİP teslimden ${rules.intradayGate} dk, KGÜP ${rules.planGate} dk önce kapanır. TEİAŞ talimatı veya kısıt listesi planı daha erken kilitleyebilir.`;

    const messageText = buildMessage({
        day: rules.day,
        seller: input.seller,
        lostMw: input.lostMw,
        startMin,
        returnClockMin,
        returnNextDay,
        isExample: input.isExample,
        dbpInForce: rules.dbpInForce,
        dbpDeadlineText,
        meetsPlantThreshold,
        saleAndPlanHours,
        planOnlyHours,
        closedHours,
        hasAnySun,
        tomorrowLine,
    });

    return {
        day: rules.day,
        seller: input.seller,
        lostMw: input.lostMw,
        startMin,
        returnClockMin,
        returnNextDay,
        endMin,
        durationMin,
        isExample: input.isExample,
        dbpInForce: rules.dbpInForce,
        dbpDeadlineMin,
        dbpDeadlineNextDay,
        dbpDeadlineText,
        meetsPlantThreshold,
        hours,
        affectedHours,
        saleAndPlanHours,
        planOnlyHours,
        closedHours,
        firstSaleOpen,
        hasTodaySun,
        hasTomorrowSun,
        hasAnySun,
        headline,
        dbpLine,
        ownNotes,
        saleLine,
        tomorrowLine,
        assumptionLine,
        messageText,
    };
}
