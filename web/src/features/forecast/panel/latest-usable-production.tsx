"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { AppLink } from "@/ui/app-link";
import { Notice } from "@/ui/ui";

// Matches METER_LAG_DAYS (2) + 3 in src/pyracast/forecast_method/levels.py.
export const LATEST_USABLE_PRODUCTION_WARNING_DAYS = 5;

const DAY_MS = 86_400_000;
const ISO_DAY = /^(\d{4})-(\d{2})-(\d{2})$/;

function utcDayMs(day: string): number | null {
    const match = ISO_DAY.exec(day);
    if (!match) return null;
    const year = Number(match[1]);
    const month = Number(match[2]);
    const date = Number(match[3]);
    const ms = Date.UTC(year, month - 1, date);
    const check = new Date(ms);
    if (
        check.getUTCFullYear() !== year ||
        check.getUTCMonth() + 1 !== month ||
        check.getUTCDate() !== date
    )
        return null;
    return ms;
}

export function isLatestUsableProductionStale(
    forecastDate: string,
    latestUsableDay: string | null | undefined,
): boolean {
    if (!latestUsableDay) return false;
    const target = utcDayMs(forecastDate);
    const latest = utcDayMs(latestUsableDay);
    if (target === null || latest === null) return false;
    return (target - latest) / DAY_MS > LATEST_USABLE_PRODUCTION_WARNING_DAYS;
}

export function LatestUsableProductionLine({
    forecastDate,
    latestUsableDay,
}: {
    forecastDate: string;
    latestUsableDay: string | null | undefined;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    if (
        !latestUsableDay ||
        isLatestUsableProductionStale(forecastDate, latestUsableDay)
    )
        return null;
    return (
        <p className="fine" data-latest-usable-production="current">
            {t("latestUsableProduction", {
                day: format.day(latestUsableDay),
            })}
        </p>
    );
}

export function LatestUsableProductionNotice({
    forecastDate,
    latestUsableDay,
    importHref,
}: {
    forecastDate: string;
    latestUsableDay: string | null | undefined;
    importHref?: string;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    if (
        !latestUsableDay ||
        !isLatestUsableProductionStale(forecastDate, latestUsableDay)
    )
        return null;
    return (
        <div data-latest-usable-production="warning">
            <Notice warning>
                <div>
                    {t("latestUsableProduction", {
                        day: format.day(latestUsableDay),
                    })}
                </div>
                <div>
                    {t("latestUsableProductionStale")}
                    {importHref && (
                        <>
                            {" "}
                            <AppLink href={importHref}>
                                {t("latestUsableProductionImport")}
                            </AppLink>
                        </>
                    )}
                </div>
            </Notice>
        </div>
    );
}
