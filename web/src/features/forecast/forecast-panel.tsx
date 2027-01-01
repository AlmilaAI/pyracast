"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { lazy, Suspense, useId, useState, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { sectionUnavailable } from "@/lib/on-demand";
import { contactEmail } from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { ContactText } from "@/ui/contact-email";
import { useExportPlant } from "@/ui/export-plant";
import { useMediaQuery } from "@/ui/media-query";
import { PlantUnits } from "@/ui/plant-units";
import { SkeletonRows } from "@/ui/skeleton";
import { Notice, ReadFailed, RefreshFailed } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { Performance } from "./comparison-figures";
import { useComparisonReason } from "./comparison-reason";
import type { PastDayComparison } from "./past-day-comparison";
import { useDeadlines } from "./panel/day-clock";
import { ForecastActions, useForecastRenewal } from "./panel/forecast-actions";
import styles from "./panel/forecast-day-view.module.css";
import {
    DayFigures,
    ForecastHeading,
    NoTotalNotice,
} from "./panel/forecast-summary";
import { RetrospectiveExport } from "./panel/retrospective-export";
import "./panel/return-hour-trial.module.css";
import type { ReturnHourTrialData } from "./panel/use-return-hour-trial";
import { useShownDay } from "./panel/use-shown-day";

const ForecastIntervals = lazy(() =>
    import("./forecast-intervals").then(
        (module) => ({ default: module.ForecastIntervals }),
        sectionUnavailable,
    ),
);

const DayNotes = dynamic(
    () =>
        import("./panel/day-notes").then(
            (module) => module.DayNotes,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const ForecastWait = dynamic(
    () =>
        import("@/features/plant/forecast-wait").then(
            (module) => module.ForecastWait,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const ReturnHourTrialSection = dynamic(
    () =>
        import("./panel/return-hour-trial").then(
            (module) => module.ReturnHourTrialSection,
            sectionUnavailable,
        ),
    { loading: () => null },
);

function trialChoiceSummary(trial: ReturnHourTrialData): string {
    const labelOf = new Map(trial.choices.map((c) => [c.value, c.label]));
    if (trial.outages.length === 1)
        return labelOf.get(trial.outages[0]!.choice) ?? "";
    return trial.outages
        .map((o) => `${o.label}: ${labelOf.get(o.choice) ?? ""}`)
        .join(", ");
}

function WhyMissing({ forecast }: { forecast: Forecast }) {
    const t = useTranslations("Forecast");
    const freshness = useTranslations("Enums.Freshness");
    const format = useFormat();
    if (forecast.forecasts_off_since)
        return (
            <p>
                <ContactText
                    text={t("offSince", {
                        day: format.weekdayDay(
                            forecast.forecasts_off_since,
                            forecast.date,
                        ),
                        contact: contactEmail,
                    })}
                />
            </p>
        );
    if (forecast.forecast_reasons.length)
        return <ForecastWait reasons={forecast.forecast_reasons} />;
    return (
        <>
            <p>{freshness("missing")}</p>
            {forecast.readings_unavailable && (
                <p className="fine">{t("waitUnavailable")}</p>
            )}
        </>
    );
}

function PastDayNotes({ pastDay }: { pastDay: PastDayComparison }) {
    const reasonText = useComparisonReason();
    if (pastDay.kind === "failed")
        return <ReadFailed resource={pastDay.resource} />;
    if (pastDay.kind !== "hours" && pastDay.kind !== "no_hours") return null;
    const reason = reasonText(pastDay.reason);
    return (
        <>
            {pastDay.kind === "hours" && (
                <RefreshFailed resource={pastDay.resource} />
            )}
            {reason && <Notice>{reason}</Notice>}
        </>
    );
}

function PanelFooter({
    date,
    isPast,
    onOpenExport,
}: {
    date: string;
    isPast: boolean;
    onOpenExport?: () => void;
}) {
    const t = useTranslations("Forecast");
    const tw = useTranslations("PlantWorkspace");
    const { tenantId, regionId } = useExportPlant();
    const { manage, propose } = useWorkspaceCapabilities();
    return (
        <div className={styles.footerLinks}>
            {isPast ? (
                <AppLink
                    className={styles.textLink}
                    href={routes.plant(tenantId, regionId, "production", {
                        view: "comparison",
                        start: date,
                        end: date,
                    })}
                >
                    {tw("openComparison")}
                </AppLink>
            ) : (
                (manage || propose) && (
                    <AppLink
                        className={styles.textLink}
                        href={routes.plant(tenantId, regionId, "outages")}
                    >
                        {t("addPlannedOutage")}
                    </AppLink>
                )
            )}
            {onOpenExport && (
                <button
                    type="button"
                    className={`${styles.textLink} ${styles.mobileExportTrigger}`}
                    onClick={onOpenExport}
                >
                    {tw("exportData")}
                </button>
            )}
        </div>
    );
}

function currentOffer(
    { offer }: Forecast,
    { shown, moment, trial, plan }: ReturnType<typeof useShownDay>,
) {
    if (
        !offer ||
        shown.kind !== "issued" ||
        moment.phase !== "coming" ||
        !moment.gates ||
        moment.now >= Date.parse(moment.gates.sale) ||
        trial.open ||
        trial.rejected ||
        trial.pending ||
        trial.failed ||
        plan.kind !== "ready"
    )
        return {};
    return {
        offer,
        sale: {
            start: Date.parse(moment.gates.day_start),
            lots: offer.lots.map((row) => row.at(-1)!),
        },
    };
}

export function ForecastPanel({
    forecast,
    sentAt,
    retrying = false,
    refreshing = false,
    readFailed = false,
    productionFromFiles = false,
    afterTotal,
    comparison,
    onRefresh,
    onOpenExport,
}: {
    forecast: Forecast;
    sentAt: number;
    retrying?: boolean;
    refreshing?: boolean;
    readFailed?: boolean;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
    comparison?: Loaded<Performance>;
    onRefresh?: () => void;
    onOpenExport?: () => void;
}) {
    const performance = useTranslations("ForecastPerformance");
    const format = useFormat();
    const plant = useExportPlant();
    const isNarrow = useMediaQuery("(max-width: 900px)");
    const loadingId = useId();
    const [table, setTable] = useState<HTMLTableElement | null>(null);

    const { date, timezone } = forecast;
    const shownDay = useShownDay({ forecast, sentAt, comparison, onRefresh });
    const {
        shown,
        displayed,
        resolution,
        trial,
        pastDay,
        units,
        moment,
        plan,
        view,
        names,
    } = shownDay;
    const issued = shown.kind === "issued";
    const isLoading = pastDay.kind === "loading";
    const isPast = moment.phase === "past";
    const renewal = useForecastRenewal(forecast, isPast, {
        retrying,
        refreshing,
        readFailed,
    });
    const hours = view?.hours ?? [];
    const deadlines = useDeadlines(moment, hours, timezone);
    const time = format.intervals(
        timezone,
        [
            ...(plan.kind === "missing" ? plan.slots : []),
            ...hours,
            ...hours.flatMap((hour) => hour.quarters ?? []),
        ].map(({ start, end }) => [start, end] as const),
    );
    const formatWhen = (at: string) =>
        format.updateTime(at, plant.timezone, moment.today);
    const mustFile = moment.phase === "coming" && moment.filing && !moment.due;
    const actionsBelow = isNarrow && issued && !mustFile;
    const { offer, sale } = currentOffer(forecast, shownDay);
    const actions = issued ? (
        <ForecastActions
            forecast={forecast}
            moment={moment}
            offer={offer}
            renewal={renewal}
            plan={plan}
            choice={trial.data && trialChoiceSummary(trial.data)}
            trial={trial}
            resolution={resolution}
            loadingId={loadingId}
            formatTime={time}
            formatWhen={formatWhen}
            canJump={table !== null}
            refreshing={refreshing}
            onRefresh={onRefresh}
        />
    ) : (
        shown.kind === "retrospective" && (
            <RetrospectiveExport date={date} value={shown.value} />
        )
    );

    return (
        <PlantUnits value={units}>
            <ForecastHeading
                date={date}
                today={moment.today}
                deadlines={deadlines}
                actions={!actionsBelow && actions}
            >
                {!view && !isLoading && <WhyMissing forecast={forecast} />}
            </ForecastHeading>
            {view && names && (
                <DayFigures
                    view={view}
                    names={names}
                    formatWhen={formatWhen}
                    timezone={timezone}
                    renewal={renewal}
                    priceAwaited={forecast.price_awaited}
                />
            )}
            {shown.kind !== "none" && (
                <DayNotes
                    shown={shown}
                    forecast={displayed}
                    moment={moment}
                    renewal={renewal}
                    productionFromFiles={productionFromFiles}
                    formatWhen={formatWhen}
                />
            )}
            {view?.total === null && (
                <NoTotalNotice noDaylight={view.noDaylight} />
            )}
            <PastDayNotes pastDay={pastDay} />
            {trial.allowed && (
                <ReturnHourTrialSection {...trial} loadingId={loadingId} />
            )}
            {afterTotal}
            {isLoading && (
                <p role="status">{performance("loading_performance")}</p>
            )}
            {view && names && hours.length > 0 && (
                <Suspense fallback={<SkeletonRows variant="forecast-row" />}>
                    <ForecastIntervals
                        sale={sale}
                        view={view}
                        names={names}
                        time={time}
                        timezone={timezone}
                        tableRef={setTable}
                    />
                </Suspense>
            )}
            {actionsBelow && (
                <div className={styles.actionsBelow}>{actions}</div>
            )}
            <PanelFooter
                date={date}
                isPast={isPast}
                onOpenExport={onOpenExport}
            />
        </PlantUnits>
    );
}
