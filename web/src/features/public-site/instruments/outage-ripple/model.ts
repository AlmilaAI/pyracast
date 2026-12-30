import { decimal } from "@/lib/content/figures";
import { formatDay, shiftDay } from "@/lib/format/time";
import { ruleOn, ruleOnOrAfter, type MarketRuleBook } from "@/lib/market-rules";
import {
    dotUnclearText,
    readNumber,
    type NumberProblem,
} from "@/features/public-site/number-input";
import { clock, gatesOf, hourSpan, sunHours } from "../gates";

export type Seller = "aggregator" | "own" | "supplier";
type GateState = "sale_and_plan" | "plan_only" | "closed";
type MwProblem = NumberProblem | "nonPositive" | "tooLarge";

const MAX_LOSS_MW = 5000;
export const DRAG_STEP_MIN = 5;

const DAY_MINUTES = 24 * 60;
const HALF_DAY_MINUTES = 12 * 60;
const DAY_MS = 86_400_000;
const DEFAULT_DBP_START_DAY = "2027-01-01";

export const MW_PROBLEMS: Record<MwProblem, string> = {
    missing: "Değer girin.",
    notANumber: "Sayı girin.",
    dotUnclear: dotUnclearText,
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
    dayAheadMaxDelayMin: number | null;
    dayAheadMaxDelayFrom: { minutes: number; validFrom: string } | null;
    dbpWindowMin: number;
    dbpPlantMw: number;
    dbpPortfolioMw: number;
    dbpStartDay: string;
    dbpInForce: boolean;
};

export type OutageInput = {
    seller: Seller;
    // null when the live loss has not been entered yet (sample always passes a concrete MW).
    lostMw: number | null;
    // Minutes from 00:00 of rules.day; negative when started before the shown day.
    startMin: number;
    returnClockMin: number;
    // Minutes from 00:00 of rules.day when the reader asks (ignored for example).
    nowMin?: number;
    // Fixed when the times are entered; an open page must not move it on.
    returnDay?: string;
    isExample: boolean;
};

export const DEFAULT_INPUT: OutageInput & { lostMw: number } = {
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
    startMin: number;
    startDay: string;
    askedAt: number;
    returnClockMin: number;
    returnNextDay: boolean;
    returnLabel: string | null;
    endMin: number;
    isExample: boolean;
    hours: readonly SunnyHour[];
    affectedHours: readonly SunnyHour[];
    firstSaleOpen: SunnyHour | null;
    hasTomorrowSun: boolean;
    headline: string;
    dbpLine: string;
    notes: readonly string[];
    saleLine: string | null;
    tomorrowLine: string | null;
    assumptionLine: string | null;
    shareTitle: string;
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
    const delayOnDay = ruleOn(rules, "market.dayAheadMaxDelay", day);
    const delayAny =
        delayOnDay ?? ruleOnOrAfter(rules, "market.dayAheadMaxDelay", day);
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
        dayAheadMaxDelayMin:
            delayOnDay?.unit === "minutes" ? delayOnDay.value : null,
        dayAheadMaxDelayFrom:
            delayAny?.unit === "minutes"
                ? { minutes: delayAny.value, validFrom: delayAny.validFrom }
                : null,
        dbpWindowMin,
        dbpPlantMw: plantRule?.value ?? 30,
        dbpPortfolioMw: portfolioRule?.value ?? 50,
        dbpStartDay,
        dbpInForce: day >= dbpStartDay,
    };
}

export function datedOutageRules(
    rules: MarketRuleBook,
    today: string,
): readonly OutageRules[] {
    return [0, 1, 2].flatMap((offset) => {
        const resolved = outageRules(rules, shiftDay(today, offset));
        return resolved ? [resolved] : [];
    });
}

export function rulesForDay(
    dated: readonly OutageRules[],
    targetDay: string,
): OutageRules {
    const exact = dated.find((entry) => entry.day === targetDay);
    if (exact) return exact;
    const base = dated[0]!;
    const delay = base.dayAheadMaxDelayFrom;
    return {
        ...base,
        day: targetDay,
        dbpInForce: targetDay >= base.dbpStartDay,
        dayAheadMaxDelayMin:
            delay && targetDay >= delay.validFrom ? delay.minutes : null,
    };
}

function dayOffsetBetween(targetDay: string, shownDay: string): number {
    return Math.round(
        (Date.parse(`${targetDay}T00:00:00Z`) -
            Date.parse(`${shownDay}T00:00:00Z`)) /
            DAY_MS,
    );
}

export function inferStartDay(
    today: string,
    nowClockMin: number,
    startClockMin: number,
): string {
    return startClockMin - nowClockMin > HALF_DAY_MINUTES
        ? shiftDay(today, -1)
        : today;
}

export function minuteOf(
    day: string,
    clockMin: number,
    shownDay: string,
): number {
    return dayOffsetBetween(day, shownDay) * DAY_MINUTES + clockMin;
}

// Today's fault ends at the next such clock time after its start, an older one after the present minute.
export function returnDayOf({
    today,
    nowClockMin,
    startDay,
    startClockMin,
    returnClockMin,
}: {
    today: string;
    nowClockMin: number;
    startDay: string;
    startClockMin: number;
    returnClockMin: number;
}): string {
    const after = startDay < today ? nowClockMin : startClockMin;
    return returnClockMin <= after ? shiftDay(today, 1) : today;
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

function clampClock(value: number): number {
    if (!Number.isFinite(value)) return 0;
    const rounded = Math.round(value);
    return ((rounded % DAY_MINUTES) + DAY_MINUTES) % DAY_MINUTES;
}

export function liveWindow(
    day: string,
    clockMin: number,
    durationMin = 240,
): {
    startDay: string;
    startClockMin: number;
    returnDay: string;
    returnClockMin: number;
} {
    const startClockMin = clampClock(clockMin);
    const endTotal = startClockMin + durationMin;
    return {
        startDay: day,
        startClockMin,
        returnDay: shiftDay(day, Math.floor(endTotal / DAY_MINUTES)),
        returnClockMin: endTotal % DAY_MINUTES,
    };
}

function shareTitleOf(seller: Seller): string {
    if (seller === "aggregator") return "Arıza bildirimi";
    if (seller === "supplier")
        return "Arıza bildirimi — görevli tedarik şirketi";
    return "Arıza bilgisi";
}

function tomorrowLineOf(
    rules: OutageRules,
    askedAt: number,
    reachesTomorrow: boolean,
): string | null {
    if (!reachesTomorrow) return null;
    const offersClock = clock(rules.offersMin);
    const planClock = clock(rules.planMin);
    const intradayOpenClock = clock(rules.intradayOpenMin);
    if (askedAt < rules.offersMin) {
        return `Arıza yarına sarkıyor: yarının teklifini (son ${offersClock}), EAK ve KGÜP'ünü (son ${planClock}) kalan güce göre verin.`;
    }
    if (rules.dayAheadMaxDelayMin !== null) {
        const delayedOffersMin = rules.offersMin + rules.dayAheadMaxDelayMin;
        if (askedAt < delayedOffersMin && askedAt < rules.planMin) {
            return `Arıza yarına sarkıyor: teklif kapanışı ertelendiyse (en geç ${clock(delayedOffersMin)}) yarının teklifini, her durumda EAK ve KGÜP'ünü (son ${planClock}) kalan güce göre verin.`;
        }
    }
    if (askedAt < rules.planMin) {
        return `Arıza yarına sarkıyor: yarının teklifi kapandı; EAK ve KGÜP'ü kalan güce göre verin (son ${planClock}), satışı GİP açılınca (${intradayOpenClock}) düzeltin.`;
    }
    if (askedAt < rules.intradayOpenMin) {
        return `Arıza yarına sarkıyor: yarının teklifi ve ilk planı kapandı; KGÜP'ü güncelleyin, satışı GİP açılınca (${intradayOpenClock}) düzeltin.`;
    }
    return "Arıza yarına sarkıyor: yarının teklifi ve ilk planı kapandı; yarının satışını GİP'te, planını KGÜP'te güncelleyin.";
}

function buildMessage(params: {
    day: string;
    seller: Seller;
    lostMw: number | null;
    startDay: string;
    startMin: number;
    returnDay: string;
    returnClockMin: number;
    askedAt: number;
    isExample: boolean;
    dbpInForce: boolean;
    dbpPassed: boolean;
    dbpDeadlineDay: string;
    dbpDeadlineMin: number;
    meetsPlantThreshold: boolean;
    saleAndPlanHours: readonly SunnyHour[];
    planOnlyHours: readonly SunnyHour[];
    closedHours: readonly SunnyHour[];
    unchangedLine: string | null;
    tomorrowLine: string | null;
}): string {
    const {
        day,
        seller,
        lostMw,
        startDay,
        startMin,
        returnDay,
        returnClockMin,
        askedAt,
        isExample,
        dbpInForce,
        dbpPassed,
        dbpDeadlineDay,
        dbpDeadlineMin,
        meetsPlantThreshold,
        saleAndPlanHours,
        planOnlyHours,
        closedHours,
        unchangedLine,
        tomorrowLine,
    } = params;
    const startDate = formatDay("tr", startDay);
    const returnDate = formatDay("tr", returnDay);
    const askedDay = shiftDay(day, Math.floor(askedAt / DAY_MINUTES));
    const askedStamp = `${formatDay("tr", askedDay)} ${clock(askedAt)} itibarıyla:`;

    const lines: string[] = [];
    if (isExample) lines.push("ÖRNEK");
    lines.push(shareTitleOf(seller));
    lines.push("Santral: [adını yazın]");
    lines.push(
        lostMw === null
            ? "Kayıp güç: [MW yazın]"
            : `Kayıp güç: ${decimal(lostMw)} MW`,
    );
    lines.push(`Başlangıç: ${startDate} ${clock(startMin)}`);
    lines.push(`Beklenen dönüş: ${returnDate} ${clock(returnClockMin)}`);
    lines.push("Neden: [yazın]");

    if (seller === "supplier") {
        lines.push(
            "Portföy planınız için paylaşıyoruz. Dönüş saati veya güç değişirse yeniden yazacağız.",
        );
        return lines.join("\n");
    }

    lines.push(askedStamp);

    if (unchangedLine) {
        lines.push(unchangedLine);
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
    if (dbpInForce) {
        const dbpTime =
            dbpDeadlineDay === startDay
                ? clock(dbpDeadlineMin)
                : `${formatDay("tr", dbpDeadlineDay)} ${clock(dbpDeadlineMin)}`;
        const deadlineClause = dbpPassed
            ? `son saat ${dbpTime} geçti`
            : `son ${dbpTime}`;
        const dbpPrefix = seller === "aggregator" ? "DBP:" : "DBP girişi:";
        const dbpLine = meetsPlantThreshold
            ? `${dbpPrefix} ${deadlineClause}`
            : `${dbpPrefix} gerekiyorsa ${deadlineClause}`;
        const saleCanChange =
            !unchangedLine &&
            (saleAndPlanHours.length > 0 || tomorrowLine !== null);
        lines.push(
            saleCanChange
                ? `${dbpLine}; satış açıklamadan sonra düzeltilir`
                : dbpLine,
        );
    }
    lines.push("Dönüş saati veya güç değişirse yeniden yazacağız.");
    if (
        seller === "aggregator" &&
        lines.some((line) => /EAK|KGÜP/.test(line))
    ) {
        lines.push("EAK ve KGÜP'ü biz veriyorsak onları biz güncelleriz.");
    }
    return lines.join("\n");
}

function dbpDeadlineLabel(
    deadlineMin: number,
    dayOffset: number,
    deadlineDay: string,
): string {
    const time = clock(deadlineMin);
    if (dayOffset === 0) return time;
    if (dayOffset === 1) return `${time} (yarın)`;
    if (dayOffset === -1) return `${time} (dün)`;
    return `${time} (${formatDay("tr", deadlineDay)})`;
}

function dbpDecisionCopy(params: {
    seller: Seller;
    lossKnown: boolean;
    meetsPlantThreshold: boolean;
    dbpInForce: boolean;
    dbpPassed: boolean;
    dbpDeadlineText: string;
    reachesDbpStart: boolean;
    hasOpenSale: boolean;
    hasOpenPlanOnly: boolean;
    rules: OutageRules;
}): { headline: string; dbpLine: string; notes: readonly string[] } {
    const {
        seller,
        lossKnown,
        meetsPlantThreshold,
        dbpInForce,
        dbpPassed,
        dbpDeadlineText,
        reachesDbpStart,
        hasOpenSale,
        hasOpenPlanOnly,
        rules,
    } = params;
    const dbpWindowText =
        rules.dbpWindowMin % 60 === 0
            ? `${rules.dbpWindowMin / 60} saat`
            : `${rules.dbpWindowMin} dk`;
    const notInForceLine = `EPİAŞ Dâhilî Bilgi Platformu'nda (DBP) ${dbpWindowText} içinde açıklama zorunluluğu ${formatDay("tr", rules.dbpStartDay)} günü yürürlüğe girer.`;
    const deadline = dbpPassed
        ? `son saat ${dbpDeadlineText} geçti`
        : `son ${dbpDeadlineText}`;

    if (seller === "supplier") {
        return {
            headline: "Görevli tedarik şirketinize bildirin.",
            dbpLine:
                "Dağıtıma bağlı lisanssız santrallerde toplu KGÜP ve EAK bildirimini görevli tedarik şirketi yapar; santral adı, kayıp MW, tarihli başlangıç ve beklenen dönüş, neden ve değişiklikleri paylaşın.",
            notes: [
                "On yıllık alım süresi biten uygun tesisler toplayıcıyla çalışabilir; OSB mülkiyetindeki lisanssız tesisler toplayıcılık dışındadır.",
                "İletime bağlı lisanssız santralde zorunlu kaybı TEİAŞ'a siz bildirir, KGÜP ve EAK'yi de kendiniz verirsiniz.",
            ],
        };
    }

    if (seller === "aggregator")
        return {
            headline: "Toplayıcınıza hemen bildirin.",
            dbpLine: !dbpInForce
                ? notInForceLine
                : meetsPlantThreshold
                  ? `Dâhilî Bilgi Platformu (DBP) açıklamasını toplayıcı yapar; ${deadline}.`
                  : !lossKnown
                    ? `Tesis kaybı ${decimal(rules.dbpPlantMw)} MW veya portföy kaybı ${decimal(rules.dbpPortfolioMw)} MW'a ulaşırsa, santral yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaysa veya olay fiyatı etkileyebilecekse Dâhilî Bilgi Platformu'nda (DBP) toplayıcı açıklar; ${deadline}.`
                    : `Portföydeki kayıp ${decimal(rules.dbpPortfolioMw)} MW'a ulaşırsa, santral yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaysa veya olay fiyatı etkileyebilecekse Dâhilî Bilgi Platformu'nda (DBP) toplayıcı açıklar; ${deadline}.`,
            notes: [
                "Santraliniz iletime bağlıysa zorunlu kaybı TEİAŞ'a siz bildirin; lisanssızsa üretim planını (KGÜP) ve kullanılabilir gücü (EAK) de siz verirsiniz.",
            ],
        };

    const gridNote =
        "İletime bağlıysanız zorunlu kaybı tahmini süresiyle TEİAŞ'a bildirin; dengeleme birimiyseniz önce MYTM ile görüşüp PYS'ye girin.";
    const marketNote = hasOpenSale
        ? "Açık saatlerde satışı GİP'te, planı KGÜP'te ayrı ayrı güncelleyin."
        : hasOpenPlanOnly
          ? "Satışı kapanan açık saatlerde yalnızca KGÜP güncellenebilir; satış açığını kapatmaz."
          : null;

    if (!dbpInForce) {
        const notes = [gridNote, ...(marketNote ? [marketNote] : [])];
        return {
            headline:
                "Kurulu gücünüz 10 MW veya üzerindeyse arızayı hemen bildirin.",
            dbpLine: reachesDbpStart
                ? `${notInForceLine} Arıza ${formatDay("tr", rules.dbpStartDay)} günü sürüyorsa o gün yeniden değerlendirin; geriye dönük süre doğmaz.`
                : `${notInForceLine} Arıza o gün sürüyorsa açıklama gerekip gerekmediğine yeniden bakın.`,
            notes,
        };
    }

    const tradeNote = meetsPlantThreshold
        ? "Açıklamadan önce işlem yapmayın; eksik üretim için elektrik almak da buna dâhil."
        : "Açıklama gerekiyorsa önce açıklayın, sonra işlem yapın; eksik üretim için elektrik almak da buna dâhil.";
    const notes = [tradeNote, gridNote, ...(marketNote ? [marketNote] : [])];

    if (!lossKnown)
        return {
            headline:
                "Kayıp gücü girin; DBP gerekip gerekmediğini kontrol edin.",
            dbpLine: `Tesis kaybı ${decimal(rules.dbpPlantMw)} MW, portföy kaybı ${decimal(rules.dbpPortfolioMw)} MW ve üzeriyse, olay fiyatı önemli ölçüde etkileyebilecek dâhilî bilgiyse veya santral yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaysa açıklayın; ${deadline}.`,
            notes,
        };
    if (!meetsPlantThreshold)
        return {
            headline: "DBP gerekip gerekmediğini kontrol edin.",
            dbpLine: `Tesis kaybı ${decimal(rules.dbpPlantMw)} MW eşiğinin altında. Portföy kaybı ${decimal(rules.dbpPortfolioMw)} MW'a ulaşıyorsa, olay fiyatı önemli ölçüde etkileyebilecek dâhilî bilgiyse veya santral yenilenebilir enerji kaynak garantisi (YEK-G) kapsamındaysa açıklayın; ${deadline}.`,
            notes,
        };
    if (dbpPassed) {
        return {
            headline: "Dâhilî Bilgi Platformu'na (DBP) hemen girin.",
            dbpLine: `Son saat ${dbpDeadlineText} geçti. Kayıp MW, başlangıç, beklenen dönüş ve neden; değişiklikleri gecikmeden güncelleyin. Gece ve tatilde de geçerli.`,
            notes,
        };
    }
    return {
        headline: `Dâhilî Bilgi Platformu'na (DBP) girin, son ${dbpDeadlineText}.`,
        dbpLine:
            "Kayıp MW, başlangıç, beklenen dönüş ve neden; değişiklikleri gecikmeden güncelleyin. Gece ve tatilde de geçerli.",
        notes,
    };
}

export function evaluateOutage(
    input: OutageInput,
    rules: OutageRules,
): OutageEvaluation {
    const startMin = Number.isFinite(input.startMin)
        ? Math.round(input.startMin)
        : 0;
    const nowMin = input.isExample
        ? startMin
        : Number.isFinite(input.nowMin)
          ? Math.round(input.nowMin!)
          : startMin;
    const askedAt = Math.max(startMin, nowMin);

    const startDayOffset = Math.floor(startMin / DAY_MINUTES);
    const startDay = shiftDay(rules.day, startDayOffset);
    const returnClockMin = clampClock(input.returnClockMin);
    const returnDay =
        input.returnDay ??
        returnDayOf({
            today: rules.day,
            nowClockMin: nowMin,
            startDay,
            startClockMin: clampClock(startMin),
            returnClockMin,
        });
    const endMin = minuteOf(returnDay, returnClockMin, rules.day);
    const returnNextDay = endMin >= DAY_MINUTES;
    const returnLabel = returnNextDay
        ? "yarın"
        : returnDay === startDay
          ? null
          : returnDay === rules.day
            ? "bugün"
            : formatDay("tr", returnDay);

    const dbpInForce = startDay >= rules.dbpStartDay;
    const dbpDeadlineMin = startMin + rules.dbpWindowMin;
    const dbpDeadlineDayOffset = Math.floor(dbpDeadlineMin / DAY_MINUTES);
    const dbpDeadlineDay = shiftDay(rules.day, dbpDeadlineDayOffset);
    const dbpDeadlineText = dbpDeadlineLabel(
        dbpDeadlineMin,
        dbpDeadlineDayOffset,
        dbpDeadlineDay,
    );
    const dbpPassed =
        dbpInForce && !input.isExample && nowMin >= dbpDeadlineMin;
    const lossKnown = input.lostMw !== null;
    const meetsPlantThreshold =
        input.lostMw !== null && input.lostMw >= rules.dbpPlantMw;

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
        const saleClosed = askedAt >= saleLimitMin;
        const planClosed = askedAt >= planLimitMin;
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

    const reachesDbpStart = !dbpInForce && returnDay >= rules.dbpStartDay;
    const { headline, dbpLine, notes } = dbpDecisionCopy({
        seller: input.seller,
        lossKnown,
        meetsPlantThreshold,
        dbpInForce,
        dbpPassed,
        dbpDeadlineText,
        reachesDbpStart,
        hasOpenSale: saleAndPlanHours.length > 0,
        hasOpenPlanOnly: planOnlyHours.length > 0,
        rules,
    });

    const isSupplier = input.seller === "supplier";
    const unchangedLine = hasAnySun
        ? null
        : endMin <= 0
          ? "Dönüş saati geçti; bugünün satışı ve planı değişmez."
          : "Bu saatlerde güneş yok; satış ve plan değişmez.";
    const saleLine = isSupplier
        ? null
        : unchangedLine
          ? unchangedLine
          : firstSaleOpen
            ? `Satışı düzeltilebilen ilk saat ${firstSaleOpen.span}, son ${clock(firstSaleOpen.saleLimitMin)}.`
            : hasTodaySun
              ? "Bugün satışı düzeltilebilecek saat kalmadı."
              : null;

    const tomorrowLine = isSupplier
        ? null
        : tomorrowLineOf(rules, askedAt, hasTomorrowSun);
    const assumptionLine = isSupplier
        ? null
        : "TEİAŞ talimatı veya kısıt listesi planı daha erken kilitleyebilir.";
    const shareTitle = shareTitleOf(input.seller);

    const messageText = buildMessage({
        day: rules.day,
        seller: input.seller,
        lostMw: input.lostMw,
        startDay,
        startMin,
        returnDay,
        returnClockMin,
        askedAt,
        isExample: input.isExample,
        dbpInForce,
        dbpPassed,
        dbpDeadlineDay,
        dbpDeadlineMin,
        meetsPlantThreshold,
        saleAndPlanHours,
        planOnlyHours,
        closedHours,
        unchangedLine,
        tomorrowLine,
    });

    return {
        day: rules.day,
        seller: input.seller,
        startMin,
        startDay,
        askedAt,
        returnClockMin,
        returnNextDay,
        returnLabel,
        endMin,
        isExample: input.isExample,
        hours,
        affectedHours,
        firstSaleOpen,
        hasTomorrowSun,
        headline,
        dbpLine,
        notes,
        saleLine,
        tomorrowLine,
        assumptionLine,
        shareTitle,
        messageText,
    };
}
