import type { DeliveryGates } from "../gates";

export type Regime = "direct" | "aggregator";
export type StationIndex = 0 | 1 | 2 | 3;
export type TrippedMask = readonly [boolean, boolean, boolean, boolean];
export type GateKind = "locked" | "plan_only" | "sale_and_plan";
type DbpTone = "none" | "within" | "boundary" | "late";

const STATION_COUNT = 4;
export const STATION_MW = 10;
export const PLANT_CAPACITY_MW = STATION_COUNT * STATION_MW;
const DBP_PLANT_THRESHOLD_MW = 30;
export const DBP_WINDOW_MIN = 60;

export const MIN_FAULT_START_MIN = 0;
export const MAX_FAULT_START_MIN = 23 * 60 + 55;
export const MIN_RETURN_MIN = 5;
export const MAX_RETURN_MIN = 24 * 60;
export const TIME_STEP_MIN = 5;
export const TIME_BUTTON_STEP_MIN = 15;
const MIN_DURATION_MIN = 5;

export const DELAY_MIN = 0;
export const DELAY_MAX = 90;
export const DELAY_PRESETS = [15, 59, 60, 61] as const;

export const STATION_NAMES = ["Köşk 1", "Köşk 2", "Köşk 3", "Köşk 4"] as const;

// Daylight display strip (06:00–20:00, 14 hourly intervals).
export const DAYLIGHT_HOURS = [
    6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19,
] as const;

// Synthetic 40 MW clear-sky hourly generation profile in tenths of MW (exact integers avoid float drift).
const PRE_FAULT_TENTHS: readonly number[] = [
    0, 0, 0, 0, 0, 0, 24, 88, 176, 264, 332, 376, 388, 372, 328, 256, 168, 80,
    20, 4, 0, 0, 0, 0,
];

export const PRE_FAULT_MW: readonly number[] = PRE_FAULT_TENTHS.map(
    (tenths) => tenths / 10,
);

// Exact rational denominator: 10 (tenths MW) * 4 (stations) * 60 (minutes/hour).
const LOSS_DENOMINATOR = 10 * STATION_COUNT * 60;

const pad2 = (value: number) => String(value).padStart(2, "0");

export function clock(minute: number): string {
    const wrapped = ((Math.floor(minute) % 1440) + 1440) % 1440;
    return `${pad2(Math.floor(wrapped / 60))}:${pad2(wrapped % 60)}`;
}

function hourSpan(hour: number): string {
    return `${pad2(hour)}:00–${pad2(hour + 1)}:00`;
}

export const DEFAULT_STATE = {
    regime: "aggregator" as Regime,
    tripped: [true, false, false, false] as TrippedMask,
    faultStartMin: 10 * 60 + 5, // 10:05 -> DBP deadline 11:05
    expectedReturnMin: 14 * 60 + 5, // 14:05 -> 4-hour fault
    reportDelayMin: 15, // 10:20 -> shows locked (10), plan-only (11), sale+plan (12+)
};

export type OutageInput = {
    regime: Regime;
    tripped: TrippedMask;
    faultStartMin: number;
    expectedReturnMin: number;
    reportDelayMin: number;
};

export type HourImpact = {
    hour: number;
    span: string;
    preFaultMw: number;
    remainingMw: number;
    lostMwh: number;
    affectedFraction: number;
    affected: boolean;
    gate: GateKind;
};

type DbpAssessment = {
    tone: DbpTone;
    mandatoryThresholdMet: boolean;
    deadlineClock: string;
    deadlineNextDay: boolean;
    headline: string;
    badge: string;
    detail: string;
    thresholdNote: string;
    nightNote: string | null;
};

export type OutageEvaluation = {
    regime: Regime;
    trippedIndices: StationIndex[];
    trippedNames: string[];
    trippedCount: number;
    lostMw: number;
    availableMw: number;
    faultStartMin: number;
    expectedReturnMin: number;
    durationMin: number;
    reportDelayMin: number;
    noticeMin: number;
    noticeClock: string;
    noticeNextDay: boolean;
    preFaultTotalMwh: number;
    remainingTotalMwh: number;
    lostTotalMwh: number;
    hasDaylightLoss: boolean;
    hours: HourImpact[];
    daylightHours: HourImpact[];
    affectedHours: HourImpact[];
    affectedNightHours: number[];
    lockedAffected: number[];
    planOnlyAffected: number[];
    saleAndPlanAffected: number[];
    dbp: DbpAssessment;
    handoffText: string;
};

function clampInt(value: number, min: number, max: number): number {
    if (!Number.isFinite(value)) return min;
    return Math.min(max, Math.max(min, Math.round(value)));
}

export function formatClockWithDay(minute: number): {
    text: string;
    nextDay: boolean;
} {
    const normalized = Math.max(0, Math.round(minute));
    if (normalized === MAX_RETURN_MIN) {
        return { text: "24:00", nextDay: false };
    }
    const nextDay = normalized > MAX_RETURN_MIN;
    const base = clock(normalized);
    return {
        text: nextDay ? `${base} (ertesi gün)` : base,
        nextDay,
    };
}

export function formatDecimalTr(value: number, fractionDigits = 1): string {
    return value.toFixed(fractionDigits).replace(".", ",");
}

export function formatLossMwhTr(
    lostTotalMwh: number,
    hasDaylightLoss: boolean,
): string {
    if (hasDaylightLoss && lostTotalMwh === 0) return "<0,1 MWh";
    return `${formatDecimalTr(lostTotalMwh)} MWh`;
}

export function formatDurationTr(minutes: number): string {
    const whole = Math.max(0, Math.round(minutes));
    const hours = Math.floor(whole / 60);
    const rest = whole % 60;
    if (hours === 0) return `${rest} dk`;
    if (rest === 0) return `${hours} sa`;
    return `${hours} sa ${rest} dk`;
}

export function normalizeWindow(
    rawStart: number,
    rawEnd: number,
    changed: "start" | "end",
): { faultStartMin: number; expectedReturnMin: number } {
    const faultStartMin = clampInt(
        rawStart,
        MIN_FAULT_START_MIN,
        MAX_FAULT_START_MIN,
    );
    let expectedReturnMin = clampInt(rawEnd, MIN_RETURN_MIN, MAX_RETURN_MIN);
    if (expectedReturnMin <= faultStartMin) {
        if (changed === "start") {
            expectedReturnMin = Math.min(
                MAX_RETURN_MIN,
                faultStartMin + TIME_BUTTON_STEP_MIN,
            );
        } else {
            expectedReturnMin = Math.min(
                MAX_RETURN_MIN,
                faultStartMin + MIN_DURATION_MIN,
            );
        }
    }
    return { faultStartMin, expectedReturnMin };
}

function gateForHour(
    gates: DeliveryGates,
    noticeMin: number,
    hour: number,
): GateKind {
    const remaining = hour * 60 - noticeMin;
    if (remaining <= gates.planGate) return "locked";
    return remaining <= gates.intradayGate ? "plan_only" : "sale_and_plan";
}

function roundRationalToTenth(numerator: number, denominator: number): number {
    return Math.floor((numerator * 10 + denominator / 2) / denominator) / 10;
}

function plantThresholdPhrase(lostMw: number): string {
    if (lostMw > DBP_PLANT_THRESHOLD_MW) {
        return `${lostMw} MW kayıp 30 MW tesis eşiğini aşıyor`;
    }
    return `${lostMw} MW kayıp 30 MW tesis eşiğine ulaşıyor`;
}

function assessDbp(params: {
    regime: Regime;
    lostMw: number;
    hasDaylightLoss: boolean;
    faultStartMin: number;
    reportDelayMin: number;
}): DbpAssessment {
    const { regime, lostMw, hasDaylightLoss, faultStartMin, reportDelayMin } =
        params;
    const deadlineMin = faultStartMin + DBP_WINDOW_MIN;
    const deadline = formatClockWithDay(deadlineMin);

    if (lostMw === 0) {
        return {
            tone: "none",
            mandatoryThresholdMet: false,
            deadlineClock: "—",
            deadlineNextDay: false,
            headline: "Arıza yok",
            badge: "Devre dışı köşk yok",
            detail: "Bir veya daha fazla köşkü devre dışı bırakarak kapasite düşüşünü, piyasa kapılarını ve DBP bildirim sınırını deneyin.",
            thresholdNote:
                "1 Ocak 2027'den itibaren 30 MW tesis veya 50 MW portföy eşiğinde 1 saat içinde DBP bildirimi gerekir.",
            nightNote: null,
        };
    }

    const mandatoryThresholdMet = lostMw >= DBP_PLANT_THRESHOLD_MW;
    const remainingMin = DBP_WINDOW_MIN - reportDelayMin;
    const overdueMin = reportDelayMin - DBP_WINDOW_MIN;
    const nightNote = !hasDaylightLoss
        ? "Gün ışığı dışında üretim kaybı 0,0 MWh olsa da 1 Ocak 2027'den itibaren DBP 1 saat kuralı gece ve tatil günlerinde de geçerlidir."
        : null;

    if (regime === "aggregator") {
        const thresholdNote = mandatoryThresholdMet
            ? `${plantThresholdPhrase(lostMw)}. Toplayıcı DBP bildirimini 1 Ocak 2027'den itibaren 1 saat içinde yapar; siz piyasa katılımcısıysanız bilgiyi derhâl iletmelisiniz.`
            : `${lostMw} MW kayıp tek başına 30 MW tesis eşiğinin altında; portföy toplamı 50 MW'a ulaşırsa veya olay dâhilî bilgiyse toplayıcı 1 Ocak 2027'den itibaren 1 saat içinde DBP'de açıklar. Piyasa katılımcısıysanız her kaybı toplayıcıya derhâl bildirin.`;

        if (reportDelayMin < DBP_WINDOW_MIN) {
            return {
                tone: "within",
                mandatoryThresholdMet,
                deadlineClock: deadline.text,
                deadlineNextDay: deadline.nextDay,
                headline: "Toplayıcıya hemen bildir",
                badge:
                    reportDelayMin === 0
                        ? `Anında iletildi · DBP sınırı ${deadline.text}`
                        : `1 saat içinde · ${remainingMin} dk kaldı`,
                detail: mandatoryThresholdMet
                    ? `DBP son bildirim: ${deadline.text}. Piyasa katılımcısıysanız arızayı toplayıcıya derhâl bildirin; toplayıcı 1 saat içinde DBP web formundan kayıp MW, başlangıç, beklenen dönüş, neden ve değişiklikleri girer.`
                    : `Olay portföy eşiğine veya dâhilî bilgi kapsamına girerse DBP son bildirim ${deadline.text} olur. Piyasa katılımcısıysanız arızayı toplayıcıya derhâl bildirin.`,
                thresholdNote,
                nightNote,
            };
        }
        if (reportDelayMin === DBP_WINDOW_MIN) {
            return {
                tone: "boundary",
                mandatoryThresholdMet,
                deadlineClock: deadline.text,
                deadlineNextDay: deadline.nextDay,
                headline: "Toplayıcıya hemen bildir — 60. dakika sınırı",
                badge: `Tam sınırda (60 dk) · Son ${deadline.text}`,
                detail: mandatoryThresholdMet
                    ? `DBP son bildirim: ${deadline.text}. 60. dakikada toplayıcının web formunu doldurması için ek süre kalmaz; bilgiyi gecikmeden iletin.`
                    : `60. dakikaya ulaşıldı (${deadline.text}). Portföy toplamı 50 MW'ı bulursa veya olay dâhilî bilgiyse toplayıcının DBP girişi için süre kalmaz; bilgiyi gecikmeden iletin.`,
                thresholdNote,
                nightNote,
            };
        }
        return {
            tone: "late",
            mandatoryThresholdMet,
            deadlineClock: deadline.text,
            deadlineNextDay: deadline.nextDay,
            headline: mandatoryThresholdMet
                ? "DBP 1 saat sınırı aşıldı"
                : "1 saat penceresi geçti — toplayıcıya derhâl bildir",
            badge: `1 saat aşıldı (+${overdueMin} dk) · Son ${deadline.text}`,
            detail: mandatoryThresholdMet
                ? `DBP son bildirim saati (${deadline.text}) ${overdueMin} dk geçti. 1 Ocak 2027'den itibaren 1 saat içinde açıklama kuralı ihlal riski doğurur; toplayıcıyı derhâl bilgilendirin ve sözleşmedeki rücu maddesini gözden geçirin.`
                : `Arıza başlangıcından ${reportDelayMin} dk geçti (${deadline.text} sonrası). Portföy toplamı 50 MW'a ulaştıysa veya olay dâhilî bilgiyse 1 Ocak 2027'den itibaren 1 saatlik DBP kuralı gecikmiş olur; toplayıcıyı derhâl bilgilendirin.`,
            thresholdNote,
            nightNote,
        };
    }

    const thresholdNote = mandatoryThresholdMet
        ? `${plantThresholdPhrase(lostMw)}: 1 Ocak 2027'den itibaren 1 saat içinde DBP web formundan açıklama zorunludur (gece ve tatil dâhil).`
        : `${lostMw} MW kayıp 30 MW tesis eşiğinin altında; sayısal eşik aşılmadı. Yalnız fiyatları önemli ölçüde etkileyebilecek dâhilî bilgiyse 1 Ocak 2027'den itibaren 1 saat içinde DBP'de açıklanır.`;

    if (reportDelayMin < DBP_WINDOW_MIN) {
        return {
            tone: "within",
            mandatoryThresholdMet,
            deadlineClock: deadline.text,
            deadlineNextDay: deadline.nextDay,
            headline: mandatoryThresholdMet
                ? `DBP son bildirim: ${deadline.text}`
                : `Dâhilî bilgiyse DBP son bildirim: ${deadline.text}`,
            badge: mandatoryThresholdMet
                ? `Süre içinde (${reportDelayMin} dk · ${remainingMin} dk kaldı)`
                : `Eşik altı · 1 saat penceresinde (${remainingMin} dk kaldı)`,
            detail: mandatoryThresholdMet
                ? `1 Ocak 2027'den itibaren 1 saat içinde DBP web formundan kayıp MW, başlangıç, beklenen dönüş, neden ve sonraki değişiklikleri girin. Açıklanmadan işlem yapmayın (geri alım muafiyeti dışında).`
                : `30 MW eşiğinin altındasınız; olay dâhilî bilgi niteliğindeyse ${deadline.text} saatine kadar DBP web formundan açıklayın. Açıklanmadan dâhilî bilgiye dayanarak işlem yapmayın (geri alım muafiyeti dışında).`,
            thresholdNote,
            nightNote,
        };
    }
    if (reportDelayMin === DBP_WINDOW_MIN) {
        return {
            tone: "boundary",
            mandatoryThresholdMet,
            deadlineClock: deadline.text,
            deadlineNextDay: deadline.nextDay,
            headline: mandatoryThresholdMet
                ? `DBP son bildirim: ${deadline.text}`
                : `Dâhilî bilgiyse DBP son bildirim: ${deadline.text}`,
            badge: mandatoryThresholdMet
                ? "Tam 60. dakika sınırında"
                : "Eşik altı · 60. dakika sınırında",
            detail: mandatoryThresholdMet
                ? `1 saatlik DBP penceresinin son dakikasındasınız. 1 Ocak 2027'den itibaren 1 saat içinde DBP web formunu tamamlayın; gece ve tatil günleri de dâhildir.`
                : `Olay dâhilî bilgi kapsamındaysa 1 Ocak 2027'den itibaren 1 saatlik DBP penceresinin son dakikasındasınız (${deadline.text}); gece ve tatil günleri de dâhildir.`,
            thresholdNote,
            nightNote,
        };
    }
    return {
        tone: "late",
        mandatoryThresholdMet,
        deadlineClock: deadline.text,
        deadlineNextDay: deadline.nextDay,
        headline: mandatoryThresholdMet
            ? `DBP son bildirim aşıldı (${deadline.text})`
            : `Dâhilî bilgiyse DBP süresi aşıldı (${deadline.text})`,
        badge: mandatoryThresholdMet
            ? `Süre aşıldı (+${overdueMin} dk)`
            : `Eşik altı · 1 saat geçti (+${overdueMin} dk)`,
        detail: mandatoryThresholdMet
            ? `Arıza başlangıcından ${reportDelayMin} dk geçti; 1 Ocak 2027'den itibaren geçerli 1 saatlik DBP sınırı ${overdueMin} dk aşıldı (gece ve tatil dâhil). Bildirimi vakit kaybetmeden DBP'ye girin.`
            : `Arıza başlangıcından ${reportDelayMin} dk geçti. 30 MW eşiğinin altındasınız; ancak olay dâhilî bilgi kapsamındaysa 1 Ocak 2027'den itibaren 1 saatlik DBP sınırı ${overdueMin} dk aşılmış olur.`,
        thresholdNote,
        nightNote,
    };
}

function formatHourList(hours: readonly number[]): string {
    if (hours.length === 0) return "Yok";
    return hours.map((hour) => clock(hour * 60)).join(", ");
}

function buildHandoffText(
    gates: DeliveryGates,
    evalData: Omit<OutageEvaluation, "handoffText">,
): string {
    if (evalData.trippedCount === 0) {
        return "Devre dışı köşk yok. Arıza bildirimi oluşturmak için en az bir köşkü kapatın.";
    }
    const {
        regime,
        trippedNames,
        lostMw,
        availableMw,
        faultStartMin,
        expectedReturnMin,
        reportDelayMin,
        noticeClock,
        lostTotalMwh,
        hasDaylightLoss,
        affectedHours,
        lockedAffected,
        planOnlyAffected,
        saleAndPlanAffected,
        dbp,
    } = evalData;

    const firstAffected = affectedHours[0]?.hour;
    const lastAffected = affectedHours.at(-1)?.hour;
    const affectedSpan =
        firstAffected !== undefined && lastAffected !== undefined
            ? `${clock(firstAffected * 60)}–${formatClockWithDay((lastAffected + 1) * 60).text}`
            : "Yok";
    const endFormatted = formatClockWithDay(expectedReturnMin).text;
    const recipient =
        regime === "aggregator"
            ? "Toplayıcı operasyon masası (derhâl bildirim)"
            : "Ticaret masası / DBP-TPYS sorumlusu (doğrudan satış ≥30 MW)";
    const energyLine = hasDaylightLoss
        ? `Tahmini gün ışığı kaybı: ${formatLossMwhTr(lostTotalMwh, hasDaylightLoss)}`
        : "Tahmini gün ışığı kaybı: 0,0 MWh (gün ışığı dışı; DBP 1 saat kuralı gece/tatil dâhil geçerli)";
    const ownerAction =
        regime === "aggregator"
            ? `Aksiyon: Arızayı (kayıp MW, başlangıç, beklenen dönüş, neden ve değişiklikler) toplayıcıya derhâl iletin; toplayıcı DBP (1 saat), GİP (H−${gates.intradayGate}) ve KGÜP (H−${gates.planGate}) adımlarını yürütür.`
            : dbp.mandatoryThresholdMet
              ? `Aksiyon: 1 saat içinde DBP web formundan (kayıp MW, başlangıç, beklenen dönüş, neden ve değişiklikler) açıklama girin; açık saatlerde GİP (H−${gates.intradayGate}) ve TPYS KGÜP (H−${gates.planGate}) adımlarını ayrı ayrı kontrol edin.`
              : `Aksiyon: Olay dâhilî bilgiyse 1 saat içinde DBP web formundan (kayıp MW, başlangıç, beklenen dönüş, neden ve değişiklikler) açıklayın; açık saatlerde GİP (H−${gates.intradayGate}) ve TPYS KGÜP (H−${gates.planGate}) adımlarını ayrı ayrı kontrol edin.`;

    return [
        "[ÖRNEK SENTETİK 40 MW GES] Arıza bildirimi",
        `Alıcı: ${recipient}`,
        `Devre dışı: ${lostMw} MW (${trippedNames.join(", ")}) · Kalan emre amade: ${availableMw} MW`,
        `Başlangıç: ${clock(faultStartMin)} · Beklenen dönüş: ${endFormatted} · Bildirim anı: ${noticeClock} (+${reportDelayMin} dk)`,
        "Neden: [arıza / kesinti nedenini ekleyin; süre veya güç değişirse güncelleyin]",
        `Etkilenen saatler: ${affectedSpan} · ${energyLine}`,
        `Piyasa kapıları (${noticeClock}): Satış ve plan (H−${gates.intradayGate}): ${formatHourList(saleAndPlanAffected)} | Yalnız plan (H−${gates.planGate}): ${formatHourList(planOnlyAffected)} | Kilitli: ${formatHourList(lockedAffected)}`,
        `DBP durumu: ${dbp.headline} (${dbp.badge})`,
        ownerAction,
        "Dâhilî bilgi uyarısı: Açıklama kapsamındaki bilgi kamuya açıklanmadan işlem veya teklif yapılamaz (geri alım muafiyeti dışında).",
        "Uyarı: TEİAŞ talimatı veya kısıt listesi KGÜP'ü daha erken kilitleyebilir.",
    ].join("\n");
}

export function evaluateOutage(
    input: OutageInput,
    gates: DeliveryGates,
): OutageEvaluation {
    const { faultStartMin, expectedReturnMin } = normalizeWindow(
        input.faultStartMin,
        input.expectedReturnMin,
        "start",
    );
    const reportDelayMin = clampInt(input.reportDelayMin, DELAY_MIN, DELAY_MAX);
    const noticeMin = faultStartMin + reportDelayMin;
    const notice = formatClockWithDay(noticeMin);

    const trippedIndices: StationIndex[] = [];
    for (let i = 0; i < STATION_COUNT; i++) {
        if (input.tripped[i]) trippedIndices.push(i as StationIndex);
    }
    const trippedCount = trippedIndices.length;
    const trippedNames = trippedIndices.map((i) => STATION_NAMES[i]);
    const lostMw = trippedCount * STATION_MW;
    const availableMw = PLANT_CAPACITY_MW - lostMw;

    let totalPreFaultTenths = 0;
    let totalLostNumerator = 0;

    const hours: HourImpact[] = PRE_FAULT_TENTHS.map((preFaultTenths, hour) => {
        totalPreFaultTenths += preFaultTenths;
        const preFaultMw = preFaultTenths / 10;
        const hourStart = hour * 60;
        const hourEnd = hourStart + 60;
        const overlap =
            trippedCount === 0
                ? 0
                : Math.max(
                      0,
                      Math.min(hourEnd, expectedReturnMin) -
                          Math.max(hourStart, faultStartMin),
                  );
        const affectedFraction = overlap / 60;
        const affected = overlap > 0;
        // Exact rational loss following pyracast part_out.py (panel_share * preFaultMw bounded by availableMw):
        // Since preFaultMw <= PLANT_CAPACITY_MW, panel_share * preFaultMw <= availableMw always holds.
        const lostNumerator = preFaultTenths * trippedCount * overlap;
        totalLostNumerator += lostNumerator;
        const lostMwh = lostNumerator / LOSS_DENOMINATOR;
        const remainingMw =
            (preFaultTenths * (STATION_COUNT * 60) -
                preFaultTenths * trippedCount * overlap) /
            LOSS_DENOMINATOR;
        return {
            hour,
            span: hourSpan(hour),
            preFaultMw,
            remainingMw,
            lostMwh,
            affectedFraction,
            affected,
            gate: gateForHour(gates, noticeMin, hour),
        };
    });

    const daylightHours = DAYLIGHT_HOURS.map((h) => hours[h]!);
    const affectedHours = hours.filter((h) => h.affected);
    const affectedNightHours = affectedHours
        .filter((h) => h.preFaultMw === 0)
        .map((h) => h.hour);
    const hasDaylightLoss = totalLostNumerator > 0;

    const preFaultTotalMwh = totalPreFaultTenths / 10;
    const lostTotalMwh = roundRationalToTenth(
        totalLostNumerator,
        LOSS_DENOMINATOR,
    );
    const remainingTotalMwh = roundRationalToTenth(
        totalPreFaultTenths * (STATION_COUNT * 60) - totalLostNumerator,
        LOSS_DENOMINATOR,
    );

    const lockedAffected = affectedHours
        .filter((h) => h.gate === "locked")
        .map((h) => h.hour);
    const planOnlyAffected = affectedHours
        .filter((h) => h.gate === "plan_only")
        .map((h) => h.hour);
    const saleAndPlanAffected = affectedHours
        .filter((h) => h.gate === "sale_and_plan")
        .map((h) => h.hour);

    const dbp = assessDbp({
        regime: input.regime,
        lostMw,
        hasDaylightLoss,
        faultStartMin,
        reportDelayMin,
    });

    const base = {
        regime: input.regime,
        trippedIndices,
        trippedNames,
        trippedCount,
        lostMw,
        availableMw,
        faultStartMin,
        expectedReturnMin,
        durationMin: expectedReturnMin - faultStartMin,
        reportDelayMin,
        noticeMin,
        noticeClock: notice.text,
        noticeNextDay: notice.nextDay,
        preFaultTotalMwh,
        remainingTotalMwh,
        lostTotalMwh,
        hasDaylightLoss,
        hours,
        daylightHours,
        affectedHours,
        affectedNightHours,
        lockedAffected,
        planOnlyAffected,
        saleAndPlanAffected,
        dbp,
    };

    return {
        ...base,
        handoffText: buildHandoffText(gates, base),
    };
}
