"use client";
import { useLocale, useTranslations } from "next-intl";
import { type ReactNode, useId, useRef, useState } from "react";
import type { Forecast } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useOffline } from "@/lib/connection";
import { useFormat } from "@/lib/format/use-format";
import { forecastExportFilename } from "@/lib/exports";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { downloadServerWorkbook } from "@/lib/server-export";
import { useExportPlant } from "@/ui/export-plant";
import { Notice } from "@/ui/ui";
import type { PlanColumn } from "../day-forecast";
import type { DayMoment } from "./day-view";
import styles from "./forecast-day-view.module.css";
import {
    forecastUpdateState,
    selectedFigureQuery,
    shownForecastTime,
    shownUpdateTime,
} from "./model";
import { PlanBlock, PlanCopy } from "./plan-copy";
import type { useReturnHourTrial } from "./use-return-hour-trial";

const forecastExportPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/export/";

export type ReadState = {
    retrying: boolean;
    refreshing: boolean;
    readFailed: boolean;
};

/** Whether the shown forecast may leave the screen while a newer one is on its way. */
export function useForecastRenewal(
    forecast: Forecast,
    isPast: boolean,
    read: ReadState,
) {
    const offline = useOffline();
    const state = forecastUpdateState(forecast, { ...read, isPast, offline });
    const { late, waitEpisode, awaitingRefresh, waitingForUpdate } = state;
    const [unlockedEpisode, setUnlockedEpisode] = useState<string | null>(null);
    if (unlockedEpisode !== null && !late) setUnlockedEpisode(null);
    const unlocked = late && unlockedEpisode === waitEpisode;
    return {
        ...state,
        wait:
            awaitingRefresh || (waitingForUpdate && !late)
                ? ("waiting" as const)
                : !waitingForUpdate
                  ? null
                  : unlocked
                    ? ("previous" as const)
                    : ("late" as const),
        usePrevious: () => setUnlockedEpisode(waitEpisode),
    };
}

export type ForecastRenewal = ReturnType<typeof useForecastRenewal>;

function ForecastExport({
    forecast,
    resolution,
    disabled,
    figureKey,
    onConflict,
    minimum,
}: {
    forecast: Forecast;
    resolution: 15 | 60;
    disabled: boolean;
    figureKey: string;
    onConflict: () => boolean;
    minimum?: number;
}) {
    const t = useTranslations("Forecast");
    const dl = useTranslations("ExportDownload");
    const locale = useLocale();
    const plant = useExportPlant();
    const [status, setStatus] = useState<{
        figureKey: string;
        stamp: Forecast["figure_stamp"];
        kind: "preparing" | "changed" | "failed";
    } | null>(null);
    const state =
        status?.kind === "changed"
            ? forecast.figure_stamp && forecast.figure_stamp !== status.stamp
                ? "changed"
                : null
            : status?.figureKey === figureKey
              ? status.kind
              : null;
    const running = useRef<string | null>(null);

    async function download() {
        if (disabled || running.current === figureKey) return;
        const request = { figureKey, stamp: forecast.figure_stamp };
        running.current = figureKey;
        setStatus({ ...request, kind: "preparing" });
        try {
            const url = apiUrl(forecastExportPath, {
                path: {
                    tenant_id: plant.tenantId,
                    region_id: plant.regionId,
                    plant_id: forecast.plant_id ?? plant.id,
                },
                query: {
                    ...selectedFigureQuery(forecast, resolution),
                    ...(minimum == null ? {} : { offer: String(minimum) }),
                },
            });
            const fallback = forecastExportFilename(
                plant,
                forecast.date,
                minimum == null ? t("generation_file") : "gop",
                shownUpdateTime(forecast) ?? shownForecastTime(forecast),
            );
            await downloadServerWorkbook(url, locale, fallback);
            if (running.current === figureKey) setStatus(null);
        } catch (error) {
            if (running.current !== figureKey) return;
            if (error instanceof ApiError && error.status === 409) {
                setStatus(
                    onConflict() ? { ...request, kind: "changed" } : null,
                );
            } else {
                setStatus({ ...request, kind: "failed" });
            }
        } finally {
            if (running.current === figureKey) running.current = null;
        }
    }

    return (
        <>
            <button
                type="button"
                className="button secondary"
                disabled={disabled || state === "preparing"}
                onClick={() => void download()}
            >
                {minimum == null ? dl("download") : t("offerFile")}
            </button>
            {!disabled && (state === "failed" || state === "changed") && (
                <p role="alert">{dl(state)}</p>
            )}
        </>
    );
}

function RenewalNotice({
    renewal: { wait, usePrevious, previousAt },
    copies,
    when,
}: {
    renewal: ForecastRenewal;
    copies: boolean;
    when: (at: string) => string;
}) {
    const t = useTranslations("Forecast");
    if (!wait) return null;
    if (wait === "waiting")
        return (
            <Notice>
                {t(copies ? "exportsWaitForUpdate" : "downloadWaitsForUpdate")}
            </Notice>
        );
    if (wait === "previous")
        return (
            <Notice warning>
                {previousAt
                    ? t("usingPreviousForecastAt", { when: when(previousAt) })
                    : t("usingPreviousForecast")}
            </Notice>
        );
    return (
        <Notice warning>
            <p>
                {previousAt
                    ? t("updateTakingLongAt", { when: when(previousAt) })
                    : t("updateTakingLong")}
            </p>
            <div className="button-group">
                <button
                    type="button"
                    className="button secondary"
                    onClick={usePrevious}
                >
                    {t("usePreviousForecast")}
                </button>
            </div>
        </Notice>
    );
}

function OfferActions({
    offer,
    date,
    held,
    children,
}: {
    offer: NonNullable<Forecast["offer"]>;
    date: string;
    held: boolean;
    children: ReactNode;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const prices = offer.levels
        .map((value) => format.recorded(value))
        .join(" · ");
    return (
        <div className={styles.offer}>
            <div>
                <div className={styles.offerPrice}>
                    <strong>
                        {t("offerMinimum", { price: offer.minimum })}
                    </strong>
                    {offer.grid_unknown && plant.canEditSales && (
                        <div className="fine">
                            <AppLink
                                href={routes.plant(
                                    plant.tenantId,
                                    plant.regionId,
                                    "settings",
                                    { view: "sales" },
                                )}
                            >
                                {t("gridUnknown")}
                            </AppLink>
                        </div>
                    )}
                </div>
                <div className="fine">
                    {t("offerLevels")} {prices}
                </div>
            </div>
            <div className={styles.actions}>
                <PlanCopy
                    offer
                    primary
                    held={held}
                    plan={{
                        kind: "ready",
                        text: offer.lots
                            .map((row) => row.join("\t"))
                            .join("\n"),
                    }}
                    trial={false}
                    choice={null}
                    date={date}
                />
                {offer.upload && (
                    <>
                        {children}
                        <div className={`fine ${styles.offerWarning}`}>
                            {t("replaceOffer", {
                                market: t("publishedSource"),
                            })}
                        </div>
                    </>
                )}
            </div>
        </div>
    );
}

/** The one way the shown forecast leaves the screen, with the reason beside it when it may not. */
export function ForecastActions({
    forecast,
    offer,
    moment,
    renewal,
    plan,
    choice,
    trial,
    resolution,
    loadingId,
    formatTime,
    formatWhen,
    canJump,
    refreshing,
    onRefresh,
}: {
    forecast: Forecast;
    moment: DayMoment;
    offer: Forecast["offer"];
    renewal: ForecastRenewal;
    plan: PlanColumn;
    choice: string | null;
    trial: ReturnType<typeof useReturnHourTrial>;
    resolution: 15 | 60;
    loadingId: string;
    formatTime: (value: string) => string;
    formatWhen: (at: string) => string;
    canJump: boolean;
    refreshing: boolean;
    onRefresh?: () => void;
}) {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const reasonId = useId();
    const { figureKey, rejected, retired, failed, pending } = trial;
    const copies = moment.phase === "coming" && moment.filing;
    const held = renewal.wait === "waiting" || renewal.wait === "late";
    const choices = trial.open ? trial.choices : null;
    const column: PlanColumn =
        failed || pending ? { kind: "unavailable" } : plan;
    // What was said about one figure must not stand beside another.
    const copyKey = JSON.stringify([
        figureKey,
        rejected,
        forecast.issue?.slot_at,
        forecast.freshness,
        forecast.forecast_update?.state,
        locale,
        choices,
        choice,
        pending,
        failed,
        retired,
        held,
        column,
    ]);
    return (
        <>
            <div className={styles.actions}>
                {copies && (
                    <PlanCopy
                        key={copyKey}
                        plan={column}
                        primary={!offer && !moment.due}
                        held={rejected || held || pending}
                        trial={choices !== null}
                        choice={choice}
                        date={forecast.date}
                        description={
                            pending
                                ? loadingId
                                : !rejected && column.kind === "ready"
                                  ? undefined
                                  : reasonId
                        }
                    />
                )}
                <ForecastExport
                    key={trial.selectionKey}
                    forecast={forecast}
                    resolution={resolution}
                    figureKey={figureKey}
                    disabled={rejected || held}
                    onConflict={trial.rejectFigure}
                />
            </div>
            {offer && (
                <OfferActions
                    key={JSON.stringify([copyKey, offer])}
                    offer={offer}
                    date={forecast.date}
                    held={rejected || held || pending}
                >
                    <ForecastExport
                        forecast={forecast}
                        resolution={resolution}
                        figureKey={figureKey}
                        minimum={offer.minimum}
                        disabled={rejected || held}
                        onConflict={trial.rejectFigure}
                    />
                </OfferActions>
            )}
            <div className={styles.actionNotes}>
                {retired && (
                    <p
                        id={rejected ? reasonId : undefined}
                        className="fine"
                        role="alert"
                    >
                        {t(rejected ? "figureChanged" : "trialUnavailable")}{" "}
                        {rejected && copies && t("priorPlan")}{" "}
                        {onRefresh && (
                            <button
                                type="button"
                                className="text-button"
                                disabled={refreshing}
                                onClick={onRefresh}
                            >
                                {t("trialRefresh")}
                            </button>
                        )}
                    </p>
                )}
                {copies && !rejected && !pending && (
                    <PlanBlock
                        id={reasonId}
                        plan={column}
                        time={formatTime}
                        canJump={canJump}
                    />
                )}
                <RenewalNotice
                    renewal={renewal}
                    copies={copies}
                    when={formatWhen}
                />
            </div>
        </>
    );
}
