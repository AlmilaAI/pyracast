import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";

import type { ComparisonDayData } from "./comparison-figures";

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
    forecastName,
    provisionalRecordDays,
    sameAsForecast,
    comparedPart,
}: {
    date: string;
    includeYear: boolean;
    provisional: ComparisonDayData["evidence"]["provisional"];
    /** Only where the column is headed by another forecast. */
    forecastName?: string;
    provisionalRecordDays: number | null;
    sameAsForecast: boolean;
    comparedPart?: string;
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
            {provisional !== "none" && (
                <span className="fine">
                    {" "}
                    {t(
                        provisional === "some"
                            ? "partly_provisional"
                            : "provisional",
                    )}
                </span>
            )}
            {forecastName && <div className="fine">{forecastName}</div>}
            {comparedPart && <div className="fine">{comparedPart}</div>}
            {sameAsForecast && (
                <div className="fine">{t("same_as_forecast")}</div>
            )}
            {provisionalRecordDays !== null && (
                <div className="fine">
                    {t("provisional_forecast", { days: provisionalRecordDays })}
                </div>
            )}
        </>
    );
}
