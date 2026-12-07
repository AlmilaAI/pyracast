import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";

const compactDates = new Map<string, Intl.DateTimeFormat>();

function shortTurkishDate(value: string, timeZone: string, year?: "numeric") {
    const key = `${timeZone}/${year ?? ""}`;
    let formatter = compactDates.get(key);
    if (!formatter) {
        formatter = new Intl.DateTimeFormat("tr", {
            timeZone,
            day: "numeric",
            month: "short",
            year,
        });
        compactDates.set(key, formatter);
    }
    return formatter.format(new Date(value));
}

export function ComparisonDate({
    date,
    includeYear,
    provisional,
}: {
    date: string;
    includeYear: boolean;
    provisional: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const locale = useLocale();
    const format = useFormat();
    let label;
    if (locale === "tr") {
        label = shortTurkishDate(
            date,
            "UTC",
            includeYear ? "numeric" : undefined,
        );
    } else {
        const fullDate = format.day(date);
        label = includeYear ? fullDate : fullDate.replace(/ \d+$/, "");
    }
    return (
        <>
            <time dateTime={date}>{label}</time>
            {provisional && (
                <div className="fine">{t("provisional_production")}</div>
            )}
        </>
    );
}
