"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import type { ComponentProps } from "react";
import type { Forecast } from "@/lib/api";
import { shiftDay } from "@/lib/format/time";
import { sectionUnavailable } from "@/lib/on-demand";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { needsLongerFile } from "../day-forecast";
import { ProvisionalForecastNotice } from "../provisional-forecast";
import type { DayMoment } from "./day-view";
import type { ForecastRenewal } from "./forecast-actions";
import { AssumedPlantState } from "./forecast-basis";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import {
    dayFigure,
    forecastResult,
    stoppedDay,
    unknownScenarioIncident,
    type ForecastResult,
    type RetrospectiveValue,
} from "./model";
import type { ShownDay } from "./use-shown-day";

const DayOutages = dynamic(
    () =>
        import("./day-outages").then(
            (module) => module.DayOutages,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const OldProductionRecordNotice = dynamic(
    () =>
        import("./old-production-record").then(
            (module) => module.OldProductionRecordNotice,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const ProductionAbovePower = dynamic(
    () =>
        import("@/features/plant/production-above-power").then(
            (module) => module.ProductionAbovePower,
            sectionUnavailable,
        ),
    { loading: () => null },
);

function PlantStateNotes({
    forecast,
    moment,
    state,
    stopped,
}: {
    forecast: Forecast;
    moment: DayMoment;
    state: Forecast["assumed_state"];
    stopped: boolean;
}) {
    const t = useTranslations("Forecast");
    const outages = forecast.day_outages ?? [];
    return (
        <>
            {outages.length > 0 && (
                <DayOutages
                    outages={outages}
                    date={forecast.date}
                    timezone={forecast.timezone}
                    today={moment.today}
                    planOpen={moment.filing && moment.phase !== "past"}
                />
            )}
            {state &&
                !outages.some((item) => item.effect !== "plant_stopped") && (
                    <AssumedPlantState
                        state={state}
                        stopped={stopped}
                        forecastDate={forecast.date}
                        today={moment.today}
                    />
                )}
            {moment.phase !== "past" && state && state.stations_back > 0 && (
                <p className="fine">
                    {t("stationsBack", { count: state.stations_back })}
                </p>
            )}
        </>
    );
}

function UnknownImpactNotice({
    forecast,
    isPast,
}: {
    forecast: Forecast;
    isPast: boolean;
}) {
    const t = useTranslations("Forecast");
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const scenario = forecast.outage_scenario ?? null;
    const unknown = unknownScenarioIncident(scenario);
    if (!unknown && scenario?.status !== "unknown_impact") return null;
    const outages = routes.plant(plant.tenantId, plant.regionId, "outages");
    return (
        <Notice>
            {t("unknownImpact")}
            {manage && !isPast && (
                <>
                    {" "}
                    {t.rich("outageHelp", {
                        record: (chunks) => (
                            <AppLink
                                href={
                                    typeof unknown?.id === "number"
                                        ? `${outages}#outage-${unknown.id}`
                                        : outages
                                }
                            >
                                {chunks}
                            </AppLink>
                        ),
                    })}
                </>
            )}
        </Notice>
    );
}

/** What the reader must know about an issued forecast. */
function ForecastNotes({
    forecast,
    result,
    moment,
    renewal,
    productionFromFiles,
    formatWhen,
}: {
    forecast: Forecast;
    result: ForecastResult;
    moment: DayMoment;
    renewal: ForecastRenewal;
    productionFromFiles: boolean;
    formatWhen: (at: string) => string;
}) {
    const t = useTranslations("Forecast");
    const freshness = useTranslations("Enums.Freshness");
    const stopped = stoppedDay(forecast) !== null;
    const { time } = renewal.version;
    return (
        <>
            <PlantStateNotes
                forecast={forecast}
                moment={moment}
                stopped={stopped}
                state={
                    stopped && dayFigure(result).energy === 0
                        ? null
                        : forecast.assumed_state
                }
            />
            {forecast.freshness === "stale" && (
                <Notice warning>{freshness("stale")}</Notice>
            )}
            {forecast.readings_unavailable ? (
                <Notice>{t("readingsUnavailable")}</Notice>
            ) : forecast.old_production_day ? (
                <OldProductionRecordNotice day={forecast.old_production_day} />
            ) : (
                !forecast.production_by_upload && (
                    <LatestUsableProductionNotice
                        forecastDate={forecast.date}
                        latestUsableDay={
                            forecast.forecast_basis
                                ?.latest_usable_production_day
                        }
                        productionFromFiles={productionFromFiles}
                    />
                )
            )}
            {forecast.forecast_reasons?.some(
                ({ code }) => code === "production_above_power",
            ) && (
                <ProductionAbovePower
                    reasons={forecast.forecast_reasons}
                    surface="forecast"
                />
            )}
            <ProvisionalForecastNotice
                recordDays={forecast.provisional_record_days}
                comingDay={forecast.date === shiftDay(moment.today, 1)}
                needsLongerFile={needsLongerFile(forecast)}
            />
            {time.kind === "warning" && (
                <Notice warning>
                    {t(time.retrying ? "updateRetrying" : "updateFailed", {
                        when: formatWhen(time.at),
                    })}
                </Notice>
            )}
            <UnknownImpactNotice
                forecast={forecast}
                isPast={moment.phase === "past"}
            />
        </>
    );
}

/** What the reader must know about a past day that only the model has a forecast for. */
function ModelForecastNotes({
    forecast,
    value,
    moment,
    productionFromFiles,
}: {
    forecast: Forecast;
    value: RetrospectiveValue;
    moment: DayMoment;
    productionFromFiles: boolean;
}) {
    const t = useTranslations("Forecast");
    return (
        <>
            {forecast.forecast_update?.state === "failed" && (
                <Notice warning>{t("renewal_failed")}</Notice>
            )}
            <PlantStateNotes
                forecast={forecast}
                moment={moment}
                state={value.assumed_state}
                stopped={false}
            />
            <UnknownImpactNotice forecast={forecast} isPast />
            <LatestUsableProductionNotice
                forecastDate={forecast.date}
                latestUsableDay={
                    value.forecast_basis?.latest_usable_production_day
                }
                productionFromFiles={productionFromFiles}
            />
        </>
    );
}

/** What the reader must know about the shown day beside its figures. */
export function DayNotes({
    shown,
    ...notes
}: { shown: ShownDay["shown"] } & Omit<
    ComponentProps<typeof ForecastNotes>,
    "result"
>) {
    if (shown.kind === "issued")
        return (
            <ForecastNotes
                {...notes}
                result={forecastResult(notes.forecast) ?? shown.result}
            />
        );
    if (shown.kind === "retrospective")
        return <ModelForecastNotes {...notes} value={shown.value} />;
    return null;
}
