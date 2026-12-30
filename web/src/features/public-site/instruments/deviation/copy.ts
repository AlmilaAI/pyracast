import type { Language } from "@/i18n/language";
import { plantDay } from "@/lib/format/time";
import { fields, netOutput, InputError } from "./input";
import type { Result, Summary } from "./model";

export function labels(language: Language) {
    const tr = language === "tr";
    const [hour, sold, plan, output] = fields[language];
    return {
        hour,
        sold,
        plan,
        output,
        ptf: "PTF",
        smf: "SMF",
        direction: tr ? "Sistem yönü" : "System direction",
        rules: tr ? "Piyasa oranı" : "Market rule",
        quarter: tr ? "15 dakikalık dönem" : "Quarter-hour settlement",
        licensed: tr ? "Lisanslı GES" : "Licensed solar",
        storage: tr ? "Depolamalı GES" : "Storage-backed solar",
        faults: tr ? "Ay içindeki arıza kaydı" : "Fault entries this month",
        loss: tr
            ? "PTF’ye göre dengesizlik farkı"
            : "Imbalance difference vs PTF",
        kupst: "KÜPST",
        combined: tr ? "İki bedelin toplamı" : "Combined",
        subtotal: tr ? "Ara toplam" : "Subtotal",
        coverage: tr ? "Hesaplanan saat" : "Hours priced",
        gaps: tr ? "Eksik veya geçersiz" : "Missing or invalid",
        time: tr ? "Türkiye saati (UTC+3)" : "Türkiye time (UTC+3)",
        outputBasis: (period: string) =>
            netOutput(period)
                ? tr
                    ? "Veriş eksi çekiş, negatif olabilir."
                    : "Injection less offtake, including negative net output."
                : tr
                  ? "Şebekeye veriş, en az 0 MWh."
                  : "Injection, at least 0 MWh.",
        scope: tr
            ? "Piyasaya doğrudan satış yapan ve iki bedeli de üstlenen üretici için grup mahsuplaşması öncesi tahmin. Havuz ve destek ödemeleri hariçtir. Fatura tutarı değildir."
            : "For direct market sellers who bear both charges. Estimate before group netting, excluding pooling and support payments. Not an invoice.",
        source: (checked: string) =>
            "EPİAŞ Şeffaflık Platformu · " +
            plantDay("Europe/Istanbul", 0, new Date(checked)),
        settlement: (settled: boolean) =>
            settled
                ? tr
                    ? "Uzlaştırma sonrası veriler"
                    : "Data reviewed after settlement"
                : tr
                  ? "Uzlaştırma kontrolü bekleniyor"
                  : "Settlement review pending",
        status: (result: Result) => {
            const messages = [];
            const hasGap = (gap: "quarter" | "rules") =>
                result.days.some((day) =>
                    day.hours.some((hour) => hour.gaps.includes(gap)),
                );
            if (hasGap("quarter"))
                messages.push(
                    tr ? "15 dakikalık uzlaştırma" : "Quarter-hour settlement",
                );
            if (hasGap("rules"))
                messages.push(
                    tr ? "Saatlik kural eksik" : "Hourly rules incomplete",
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

export function problem(error: unknown, language: Language) {
    const tr = language === "tr";
    const { row, column, issue } =
        error instanceof InputError ? error : new InputError("file");
    const at = row
        ? tr
            ? `Satır ${row}, sütun ${column}. `
            : `Row ${row}, column ${column}. `
        : "";
    return (
        at +
        {
            size: tr
                ? "En çok 1 MB, 745 satır ve 4 sütun kullanın."
                : "Use at most 1 MB, 745 rows and 4 columns.",
            quotes: tr ? "Çift tırnakları düzeltin." : "Check double quotes.",
            header: tr
                ? "Sütun adlarını ve sırasını kontrol edin."
                : "Check the header names and order.",
            width: tr
                ? "Üç sütun kullanın. Saat varsa başa ekleyin."
                : "Use three columns. Add the timestamp first if present.",
            number: tr
                ? "Binlik ayırıcı olmadan en çok 7 tam ve 6 ondalık basamak girin."
                : "Use up to 7 whole and 6 fractional digits without grouping.",
            mixed: tr
                ? "Tek bir ondalık ayırıcı kullanın."
                : "Use one decimal separator throughout.",
            injection: tr
                ? "Veriş negatif olamaz."
                : "Injection cannot be negative.",
            negative: tr ? "Plan negatif olamaz." : "Plan cannot be negative.",
            timestamp: tr
                ? "Seçili dönemde bir saat başı girin."
                : "Use an hour start in the selected period.",
            duplicate: tr
                ? "Aynı saat iki kez girilmiş."
                : "Remove the duplicate hour.",
            length: tr
                ? "Her gün için gece dahil 24 satır girin veya saat sütunu ekleyin."
                : "Provide 24 rows per day including nights, or add timestamps.",
            formula: tr
                ? "Formül yerine değerleri yapıştırın."
                : "Paste values instead of formulas.",
            file: tr
                ? "Tek sayfalı XLSX veya UTF-8 CSV/TSV açın."
                : "Open a single-sheet XLSX or UTF-8 CSV/TSV.",
        }[issue]
    );
}
