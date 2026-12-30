import type { Language } from "@/i18n/language";
import { plantDay } from "@/lib/format/time";
import { daysInMonth } from "@/lib/market-month";
import { fields, InputError, netOutput, type Issue } from "./input";
import type { Gap, Result, Summary } from "./model";

const months = {
    tr: [
        "Ocak",
        "Şubat",
        "Mart",
        "Nisan",
        "Mayıs",
        "Haziran",
        "Temmuz",
        "Ağustos",
        "Eylül",
        "Ekim",
        "Kasım",
        "Aralık",
    ],
    en: [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ],
} as const;

const weekdaysFull = {
    tr: [
        "Pazar",
        "Pazartesi",
        "Salı",
        "Çarşamba",
        "Perşembe",
        "Cuma",
        "Cumartesi",
    ],
    en: [
        "Sunday",
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
    ],
} as const;

const weekdaysShort = {
    tr: ["Paz", "Pzt", "Sal", "Çar", "Per", "Cum", "Cmt"],
    en: ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
} as const;

export const pad2 = (n: number) => String(n).padStart(2, "0");

export function monthName(month: string, language: Language) {
    const idx = Number(month.slice(5, 7)) - 1;
    const label = months[language][idx];
    return label ? `${label} ${month.slice(0, 4)}` : month;
}

const monthsShortEn = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
] as const;

export function dayName(
    month: string,
    dayIndex: number,
    language: Language,
    shortMonth = false,
) {
    const idx = Number(month.slice(5, 7)) - 1;
    const label =
        shortMonth && language === "en"
            ? monthsShortEn[idx]
            : months[language][idx];
    return `${dayIndex + 1} ${label}`;
}

function fullDayDate(isoDay: string, language: Language) {
    const idx = Number(isoDay.slice(5, 7)) - 1;
    return `${Number(isoDay.slice(8, 10))} ${months[language][idx]} ${isoDay.slice(0, 4)}`;
}

export function weekday(
    month: string,
    dayIndex: number,
    language: Language,
    short = false,
) {
    const d = new Date(
        Date.UTC(
            Number(month.slice(0, 4)),
            Number(month.slice(5, 7)) - 1,
            dayIndex + 1,
        ),
    ).getUTCDay();
    return (short ? weekdaysShort : weekdaysFull)[language][d]!;
}

export const hourSpan = (start: number, end: number) =>
    `${pad2(start)}:00–${pad2(end)}:00`;

export function gapLabel(gap: Gap, language: Language) {
    const tr = language === "tr";
    return {
        sold: tr ? "Satış yok" : "No sale",
        plan: tr ? "KGÜP yok" : "No KGÜP",
        output: tr ? "Üretim yok" : "No output",
        ptf: tr ? "PTF yayımlanmadı" : "PTF not published",
        ptfRange: tr ? "PTF sınır dışı" : "PTF out of range",
        smf: tr ? "SMF yayımlanmadı" : "SMF not published",
        smfRange: tr ? "SMF sınır dışı" : "SMF out of range",
        direction: tr ? "Sistem yönü yok" : "No system direction",
        rules: tr ? "Kural eksik" : "Rule missing",
        quarter: tr ? "15 dakikalık dönem" : "Quarter-hour settlement",
    }[gap];
}

export function labels(language: Language) {
    const tr = language === "tr";
    const [hour, sold, plan, output] = fields[language];
    return {
        hour,
        sold,
        plan,
        output,
        licensed: tr ? "Lisanslı GES" : "Licensed solar",
        storage: tr ? "Depolamalı GES" : "Storage-backed solar",
        faults: tr ? "Ay içindeki arıza kaydı" : "Fault entries this month",
        faultBand: (threshold: number, many: boolean) =>
            many
                ? tr
                    ? `${threshold} veya daha fazla`
                    : `${threshold} or more`
                : tr
                  ? `En çok ${threshold - 1}`
                  : `${threshold - 1} or fewer`,
        open: tr ? "kesinleşmedi" : "not final",
        openColumn: tr ? "Dengesizlik durumu" : "Imbalance status",
        loss: tr ? "Satıştan sapma" : "Deviation from sale",
        kupst: tr ? "Plandan sapma" : "Deviation from plan",
        combined: tr ? "Toplam" : "Total",
        subtotal: tr ? "Ara toplam" : "Subtotal",
        coverage: tr ? "Hesaplanan saat" : "Hours priced",
        gaps: tr ? "Eksik" : "Missing",
        unpublished: tr ? "Henüz yayımlanmadı" : "Not published yet",
        time: tr ? "Türkiye saati (UTC+3)" : "Türkiye time (UTC+3)",
        outputBasis: (month: string) =>
            netOutput(month)
                ? tr
                    ? "Şebekeye verdiğiniz eksi çektiğiniz enerji."
                    : "Energy fed in less energy drawn."
                : tr
                  ? "Şebekeye verdiğiniz enerji."
                  : "Energy fed in.",
        scope: (storage: boolean) =>
            storage
                ? tr
                    ? "Satışını kendi yapan depolamalı GES için tahmindir, fatura değildir."
                    : "Estimate for a storage-backed solar plant selling for itself, not an invoice."
                : tr
                  ? "Satışını kendi yapan lisanslı GES için tahmindir, fatura değildir."
                  : "Estimate for a licensed solar plant selling for itself, not an invoice.",
        source: (checked: string) => {
            const iso = plantDay("Europe/Istanbul", 0, new Date(checked));
            const date = fullDayDate(iso, language);
            return tr
                ? `EPİAŞ Şeffaflık Platformu, ${date}`
                : `EPİAŞ Transparency Platform, ${date}`;
        },
        settlement: (settled: boolean) =>
            settled
                ? tr
                    ? "Uzlaştırma sonrası veriler."
                    : "Data after settlement."
                : tr
                  ? "Uzlaştırma bekleniyor, fiyatlar değişebilir."
                  : "Settlement pending, prices may change.",
        status: (result: Result) => {
            const messages = [];
            const hasGap = (gap: "quarter" | "rules") =>
                result.days.some((day) =>
                    day.hours.some((h) => h.gaps.includes(gap)),
                );
            if (hasGap("quarter"))
                messages.push(
                    tr ? "15 dakikalık uzlaştırma" : "Quarter-hour settlement",
                );
            if (hasGap("rules"))
                messages.push(
                    tr ? "Saatlik kural eksik" : "Hourly rules incomplete",
                );
            if (result.summary.open && !result.imbalanceProvisional)
                messages.push(
                    tr
                        ? "Ayın dengesizlik tutarı kesinleşmedi"
                        : "The month's imbalance amount is not final",
                );
            if (result.imbalanceProvisional)
                messages.push(
                    tr
                        ? "Dengesizlik hesabı kesinleşmedi"
                        : "Imbalance calculation not final",
                );
            if (result.kupstProvisional)
                messages.push(
                    tr
                        ? "KÜPST hesabı kesinleşmedi"
                        : "KÜPST calculation not final",
                );
            return (
                messages.join(" · ") ||
                (tr ? "Hesaplama kuralları kesin" : "Calculation rules final")
            );
        },
        coverageText: (summary: Summary) =>
            `${summary.priced}/${summary.count} ${tr ? "saat" : "hours"}`,
    };
}

type ProblemContext = {
    tr: boolean;
    language: Language;
    month: string;
    row?: number;
    column?: number;
    detail?: string;
};

function duplicateLabel(detail: string | undefined, language: Language) {
    if (!detail || !/^\d{4}-\d\d-\d\d \d\d:00$/.test(detail))
        return detail ?? "";
    const m = detail.slice(0, 7);
    const d = Number(detail.slice(8, 10)) - 1;
    return `${dayName(m, d, language)} ${detail.slice(11)}`;
}

const atPrefix = ({ tr, row, column }: ProblemContext) =>
    row
        ? tr
            ? `Satır ${row}, sütun ${column}: `
            : `Row ${row}, column ${column}: `
        : "";

const issueMessages: Record<Issue, (ctx: ProblemContext) => string> = {
    number: ({ tr, row, column, detail }) =>
        tr
            ? `Satır ${row}, sütun ${column}: “${detail ?? ""}” sayı değil.`
            : `Row ${row}, column ${column}: “${detail ?? ""}” is not a number.`,
    length: ({ tr, language, month, detail }) => {
        const count = daysInMonth(month) * 24;
        const name = monthName(month, language);
        return tr
            ? `${detail ?? 0} satır var, ${name} için ${count} satır gerekir. Saat sütunu eklerseniz eksik satırla da açılır.`
            : `${detail ?? 0} rows found, ${name} needs ${count}. With an hour column, a file with gaps opens too.`;
    },
    months: ({ tr }) =>
        tr
            ? "Dosyada birden çok ay var. Her ayı ayrı açın."
            : "The file covers more than one month. Open each month separately.",
    empty: ({ tr }) =>
        tr
            ? "Sütunlar boş. Satış, KGÜP ve üretimi doldurun."
            : "The columns are empty. Fill in sale, KGÜP and output.",
    unavailable: ({ tr, language, month, detail }) => {
        const name = monthName(detail || month, language);
        return tr ? `${name} için fiyat yok.` : `No prices for ${name}.`;
    },
    timestamp: ({ tr, row, detail }) =>
        tr
            ? `Satır ${row}: saat “${detail ?? ""}” okunamadı.`
            : `Row ${row}: hour “${detail ?? ""}” could not be read.`,
    duplicate: ({ tr, language, row, detail }) => {
        const label = duplicateLabel(detail, language);
        return tr
            ? `Satır ${row}: ${label} iki kez yazılmış.`
            : `Row ${row}: ${label} appears twice.`;
    },
    file: ({ tr }) =>
        tr
            ? "Dosya açılamadı. Tek sayfalı Excel (.xlsx) veya CSV deneyin."
            : "The file could not be opened. Try a single-sheet Excel (.xlsx) or CSV.",
    size: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr
            ? "En çok 1 MB, 745 satır ve 4 sütun kullanın."
            : "Use at most 1 MB, 745 rows and 4 columns."),
    quotes: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr ? "çift tırnakları düzeltin." : "check double quotes."),
    header: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr
            ? "sütun adlarını ve sırasını kontrol edin."
            : "check the header names and order."),
    width: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr
            ? "üç sütun kullanın, saat varsa başa ekleyin."
            : "use three columns, or add Hour first."),
    mixed: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr
            ? "tek bir ondalık ayırıcı kullanın."
            : "use one decimal separator throughout."),
    injection: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr
            ? "şebekeye veriş negatif olamaz."
            : "injection cannot be negative."),
    negative: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr ? "KGÜP negatif olamaz." : "KGÜP cannot be negative."),
    formula: (ctx) =>
        atPrefix(ctx) +
        (ctx.tr
            ? "formül yerine değerleri yapıştırın."
            : "paste values instead of formulas."),
};

export function problem(error: unknown, language: Language, month: string) {
    const err = error instanceof InputError ? error : new InputError("file");
    return issueMessages[err.issue]({
        tr: language === "tr",
        language,
        month,
        row: err.row,
        column: err.column,
        detail: err.detail,
    });
}
