import type { Language } from "@/i18n/language";
import type { AccuracyFile } from "@/lib/kgup-accuracy-file";
import { inPartOf } from "@/lib/format/turkish-number";
import { accuracyFrom, utc, type AccuracyMonth } from "../kgup-accuracy";
import { dateLocales } from "../date-locales";
import { kgupAccuracyCopy } from "../kgup-accuracy-copy";

const whole = (value: number, language: Language) =>
    new Intl.NumberFormat(language, { maximumFractionDigits: 0 }).format(value);

const monthName = (language: Language, { firstDay }: AccuracyMonth) =>
    new Intl.DateTimeFormat(dateLocales[language], {
        month: "long",
        timeZone: "UTC",
    }).format(utc(firstDay));

const dayMs = 86_400_000;
const follows = (earlier: AccuracyMonth, later: AccuracyMonth) =>
    utc(later.firstDay).getTime() - utc(earlier.lastDay).getTime() === dayMs;

/** Months in a row with the same number of plants, where it is not the total. */
function coverage(
    language: Language,
    months: readonly AccuracyMonth[],
    compared: number,
) {
    const spans: { first: AccuracyMonth; last: AccuracyMonth }[] = [];
    for (const month of months) {
        const span = spans.at(-1);
        if (span?.last.plants === month.plants && follows(span.last, month))
            span.last = month;
        else spans.push({ first: month, last: month });
    }
    return spans
        .filter(({ first }) => first.plants !== compared)
        .map(({ first, last }) => {
            const from = monthName(language, first);
            const through =
                first === last ? "" : `–${monthName(language, last)}`;
            const plants = language === "tr" ? "santral" : "plants";
            return `${from}${through} ${first.plants} ${plants}`;
        });
}

/**
 * What the home page says about the published comparison. The file is renewed without a new
 * page, so a sentence that would no longer be true is null and the page leaves it out.
 */
export function accuracyClaims(file: AccuracyFile, language: Language) {
    const accuracy = accuracyFrom(file);
    const copy = kgupAccuracyCopy(language);
    const tr = language === "tr";
    const { plantsCompared: plants, modelCloser: closer } = accuracy;
    const groups = (["all", "yekdem", "other"] as const).map((group) =>
        accuracy.totals.find((entry) => entry.group === group)!,
    );
    const months = accuracy.monthly.find(
        ({ group }) => group === "all",
    )!.months;
    const overall = groups[0]!.ofAcPower;
    const lower = Math.round(-100 * (overall.change ?? 0));
    const { yekdem, other } = file.total;
    const avoidedGwh = Math.round(
        (yekdem.plan_error_wh +
            other.plan_error_wh -
            yekdem.model_error_wh -
            other.model_error_wh) /
            1e9,
    );
    const avoided = whole(avoidedGwh, language);
    // Counted month by month: the file may lack one between its first and its last day.
    const days = months.reduce(
        (sum, { firstDay, lastDay }) =>
            sum +
            (utc(lastDay).getTime() - utc(firstDay).getTime()) / dayMs +
            1,
        0,
    );
    const closerPart = inPartOf(closer).replaceAll("'", "’");
    return {
        firstDay: accuracy.firstDay,
        lastDay: accuracy.lastDay,
        plants,
        closer,
        groups,
        months,
        overall,
        score: tr
            ? `${plants} lisanslı GES’in ${closerPart} bugünkü modelimiz, bildirilen ilk üretim programına (ilk KGÜP) göre üretime daha yakın.`
            : `At ${closer} of ${plants} licensed plants, our current model was closer to output than the first production plan filed (first KGÜP).`,
        lower:
            lower > 0 ? (tr ? `%${lower} daha az` : `${lower}% lower`) : null,
        heading:
            avoidedGwh > 0
                ? tr
                    ? `İlk KGÜP’e göre ${avoided}\u00a0GWh daha az hata`
                    : `${avoided}\u00a0GWh less error than the first KGÜP`
                : copy.resultHeading,
        days: tr ? `${days} günlük karşılaştırma` : `${days}-day comparison`,
        audience: copy.audience,
        method: [
            tr
                ? `Bugünkü modelimizi, bir gün önceki hava tahminleri ve önceki günlerin üretimiyle, ${plants} santralde ilk KGÜP’le saat saat karşılaştırdık.`
                : `We compared our current model with the first KGÜP hour by hour at ${plants} plants, using the previous day’s weather forecasts and the output of earlier days.`,
            copy.planUpdates,
            accuracy.recordedOutages && copy.recordedOutages,
        ]
            .filter(Boolean)
            .join(" "),
        everyMonth: months.every(
            ({ ofAcPower }) => ofAcPower.model < ofAcPower.plan,
        )
            ? tr
                ? `AC güce göre hata ${months.length} ayın tamamında daha düşük.`
                : `Error relative to AC capacity was lower in all ${months.length} months.`
            : null,
        coverage: coverage(language, months, plants),
        field: {
            label: [
                tr
                    ? "Her panel bir lisanslı GES."
                    : "One panel per licensed plant.",
                closer < plants &&
                    (tr
                        ? "Gümüş panelde ilk KGÜP daha yakın."
                        : "The first KGÜP was closer on silver."),
            ]
                .filter(Boolean)
                .join(" "),
            note: tr
                ? ["Bu santralde", "ilk KGÜP", "daha yakın"]
                : ["First KGÜP", "was closer", "at this plant"],
        },
    };
}
export type AccuracyClaims = ReturnType<typeof accuracyClaims>;
