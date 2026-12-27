import { useLocale, useTranslations } from "next-intl";
import type { ReactNode } from "react";
import {
    comingVersion,
    dayTotal,
    needsLongerFile,
} from "@/features/forecast/day-forecast";
import {
    formatForecastReason,
    reasonsToShow,
} from "@/features/plant/forecast-notice";
import type { Forecast, Plant } from "@/lib/api";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { PortfolioRead } from "./tomorrow";

function NoForecast({
    forecast,
    today,
}: {
    forecast: Forecast;
    today: boolean;
}) {
    const t = useTranslations("Dashboard");
    const page = useTranslations("Forecast");
    const config = useTranslations("PlantConfiguration");
    const onboarding = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const canWrite = useWorkspaceCapabilities().write;
    const reasons = reasonsToShow(forecast.forecast_reasons).map((reason) =>
        formatForecastReason(config, onboarding, reason, {
            locale,
            canWrite,
            surface: "portfolio",
        }),
    );
    if (!reasons.length && forecast.readings_unavailable)
        reasons.push(page("waitUnavailable"));
    return [t(today ? "todayNone" : "tomorrowNone"), ...reasons].join(" ");
}

function MadeAt({
    forecast,
    retrying,
}: {
    forecast: Forecast;
    retrying: boolean;
}) {
    const page = useTranslations("Forecast");
    const freshness = useTranslations("Enums.Freshness");
    const format = useFormat();
    const { time, updating } = comingVersion(forecast, retrying);
    const madeAt = () => {
        if (time.kind === "none") return null;
        const when = format.updateTime(time.at, forecast.timezone);
        return time.kind === "warning"
            ? page(time.retrying ? "updateRetrying" : "updateFailed", { when })
            : when;
    };
    return [
        madeAt(),
        updating && page("updating"),
        forecast.freshness === "stale" && freshness("stale"),
    ]
        .filter(Boolean)
        .map((part) => ` · ${part}`)
        .join("");
}

function Shown({
    today,
    forecast,
    units,
    retrying,
}: {
    forecast: Forecast;
    units: Plant["display_units"];
    today: boolean;
    retrying: boolean;
}) {
    const t = useTranslations("Dashboard");
    const config = useTranslations("PlantConfiguration");
    const canWrite = useWorkspaceCapabilities().write;
    const format = useFormat();
    const total = dayTotal(forecast);
    if (total.kind === "none")
        return <NoForecast today={today} forecast={forecast} />;
    return (
        <>
            {total.kind === "incomplete"
                ? t(today ? "todayIncomplete" : "tomorrowIncomplete")
                : t.rich(today ? "todayTotal" : "tomorrowTotal", {
                      energy: format.summaryQuantity(total.energy, units),
                      strong: (chunks: ReactNode) => <strong>{chunks}</strong>,
                  })}
            {forecast.provisional_record_days != null &&
                ` · ${t("tomorrowProvisional")}`}
            <MadeAt forecast={forecast} retrying={retrying} />
            {needsLongerFile(forecast) &&
                ` · ${config(`forecastNotice.longer_file${canWrite ? "" : "_readonly"}`)}`}
        </>
    );
}

export function TomorrowLine({
    read,
    units,
}: {
    read: PortfolioRead;
    units: Plant["display_units"];
}) {
    const t = useTranslations("Dashboard");
    const common = useTranslations("Common");
    const format = useFormat();
    if (!read.data) {
        if (read.error)
            return t(read.today ? "todayUnreadable" : "tomorrowUnreadable");
        return t(read.today ? "todayReading" : "tomorrowReading");
    }
    return (
        <>
            <Shown
                today={read.today}
                forecast={read.data}
                units={units}
                retrying={Boolean(read.retryAfter)}
            />
            {read.error &&
                ` ${common("refreshFailed", {
                    time: format.clock(read.updatedAt, deviceZone()),
                })}`}
        </>
    );
}
