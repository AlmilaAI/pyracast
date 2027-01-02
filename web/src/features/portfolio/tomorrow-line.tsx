import { useLocale, useTranslations } from "next-intl";
import type { ReactNode } from "react";
import {
    comingVersion,
    type DayTotal,
    needsLongerFile,
} from "@/features/forecast/day-forecast";
import {
    formatForecastReason,
    reasonsToShow,
} from "@/features/plant/forecast-notice";
import type { Forecast, Plant } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";

function NoForecast({ forecast }: { forecast: Forecast }) {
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
    return [t("tomorrowNone"), ...reasons].join(" ");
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
    total,
    forecast,
    units,
    retrying,
}: {
    forecast: Forecast;
    units: Plant["display_units"];
    retrying: boolean;
    total: DayTotal;
}) {
    const t = useTranslations("Dashboard");
    const config = useTranslations("PlantConfiguration");
    const canWrite = useWorkspaceCapabilities().write;
    const format = useFormat();
    if (total.kind === "none") return <NoForecast forecast={forecast} />;
    return (
        <>
            {total.kind === "incomplete"
                ? t("tomorrowIncomplete")
                : t.rich("tomorrowTotal", {
                      energy: format.summaryQuantity(total.energy, units),
                      strong: (chunks: ReactNode) => <strong>{chunks}</strong>,
                  })}
            {forecast.provisional_record_days != null &&
                ` · ${t("tomorrowProvisional", {
                    days: forecast.provisional_record_days,
                })}`}
            <MadeAt forecast={forecast} retrying={retrying} />
            {needsLongerFile(forecast) &&
                ` · ${config(`forecastNotice.longer_file${canWrite ? "" : "_readonly"}`)}`}
        </>
    );
}

export function TomorrowLine({
    total,
    read,
    units,
}: {
    read: TurnRead<Forecast>;
    total: DayTotal;
    units: Plant["display_units"];
}) {
    const t = useTranslations("Dashboard");
    const common = useTranslations("Common");
    const format = useFormat();
    if (read.fetching && total.kind === "none") return t("tomorrowReading");
    if (!read.data || (read.error && total.kind === "none"))
        return t(read.error ? "tomorrowUnreadable" : "tomorrowReading");
    return (
        <>
            <Shown
                total={total}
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
