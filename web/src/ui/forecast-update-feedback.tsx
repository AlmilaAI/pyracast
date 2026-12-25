"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef } from "react";
import { ApiError } from "@/lib/api/errors";
import { markForecastUpdating } from "@/lib/forecast-update-wait";
import { useFormat } from "@/lib/format/use-format";
import { dayAfter } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
import { routes } from "@/lib/routes";
import { AppLink } from "./app-link";
import { usePlantUnits } from "./plant-units";
import { Notice } from "./ui";

type Schemas = components["schemas"];

// What a saved outage change does to the forecast, and which email tells of it today.
export type ForecastUpdateReceipt = {
    update: Schemas["ForecastUpdateImpactOutput"] | null;
    followUp: Schemas["ChangeFollowUpOutput"] | null;
    tomorrow: Schemas["TomorrowForecastEnum"] | null;
    settingsHref: string;
};

export function forecastUpdateReceipt(
    saved: Pick<
        Schemas["IncidentOutput"],
        "forecast_update" | "change_follow_up" | "tomorrow_forecast"
    >,
    {
        tenant_id,
        region_id,
        plant_id,
    }: { tenant_id: number; region_id: number; plant_id?: number },
): ForecastUpdateReceipt | null {
    const update = saved.forecast_update ?? null;
    if (update && plant_id !== undefined)
        markForecastUpdating(plant_id, update.first_date, update.last_date);
    const followUp = saved.change_follow_up ?? null;
    const tomorrow = saved.tomorrow_forecast ?? null;
    return update || followUp || tomorrow === "unaffected"
        ? {
              update,
              followUp,
              tomorrow,
              settingsHref: routes.plant(tenant_id, region_id, "settings"),
          }
        : null;
}

export type LargeUpdateConfirmation = {
    changed_days: number;
    first_date: string;
    last_date: string;
};

export function largeUpdateConfirmation(
    error: unknown,
): LargeUpdateConfirmation | null {
    if (
        !(error instanceof ApiError) ||
        error.code !== "outage_update_confirmation_required" ||
        !error.body ||
        typeof error.body !== "object"
    )
        return null;
    const record = error.body as Record<string, unknown>;
    return typeof record.changed_days === "number" &&
        typeof record.first_date === "string" &&
        typeof record.last_date === "string"
        ? {
              changed_days: record.changed_days,
              first_date: record.first_date,
              last_date: record.last_date,
          }
        : null;
}

function updatedDay(
    { first_date, last_date }: NonNullable<ForecastUpdateReceipt["update"]>,
    today: string,
): string {
    return (
        [dayAfter(today), today].find(
            (day) => day >= first_date && day <= last_date,
        ) ?? last_date
    );
}

function TomorrowText({
    tomorrow,
}: {
    tomorrow: Schemas["TomorrowForecastEnum"];
}) {
    const t = useTranslations("ForecastUpdates");
    const units = usePlantUnits();
    return tomorrow === "zero"
        ? t("tomorrowZero", { unit: units.energy })
        : t("tomorrowUnaffected");
}

export function LargeUpdateConfirmNotice({
    impact,
    direct,
    submitLabel,
    pending,
    onConfirm,
    onEditDate,
}: {
    impact: LargeUpdateConfirmation;
    direct: boolean;
    submitLabel: string;
    pending?: boolean;
    onConfirm: () => void;
    // Left out where the form has no date to correct.
    onEditDate?: () => void;
}) {
    const t = useTranslations("ForecastUpdates");
    const format = useFormat();
    const box = useRef<HTMLDivElement>(null);
    useEffect(() => {
        box.current?.focus();
    }, [impact]);
    return (
        <div ref={box} className="notice" role="status" tabIndex={-1}>
            <p>
                {t(
                    direct
                        ? "largeUpdateConfirm"
                        : "largeUpdateConfirmProposal",
                    {
                        count: impact.changed_days,
                        first: format.day(impact.first_date),
                        last: format.day(impact.last_date),
                    },
                )}
            </p>
            <div className="button-group">
                <button
                    type="button"
                    className="button"
                    disabled={pending}
                    onClick={onConfirm}
                >
                    {submitLabel}
                </button>
                {onEditDate && (
                    <button
                        type="button"
                        className="button secondary"
                        disabled={pending}
                        onClick={onEditDate}
                    >
                        {t("editDate")}
                    </button>
                )}
            </div>
        </div>
    );
}

export function ForecastUpdatingReceipt({
    receipt: { update, followUp, tomorrow, settingsHref },
    forecast,
}: {
    receipt: ForecastUpdateReceipt;
    // Left out where the forecast is already on the screen.
    forecast?: { today: string; href: (date: string) => string };
}) {
    const t = useTranslations("ForecastUpdates");
    const format = useFormat();
    const linkTo = (date: string) =>
        forecast && (
            <>
                {" "}
                <AppLink href={forecast.href(date)}>
                    {t("viewForecast")}
                </AppLink>
            </>
        );
    const updating = () => {
        if (!update) return null;
        const first = format.day(update.first_date);
        const last = format.day(update.last_date);
        return (
            <p>
                {update.first_date === update.last_date
                    ? t("forecastUpdatingDay", { day: first })
                    : t("forecastsUpdatingRange", { first, last })}
                {!tomorrow &&
                    forecast &&
                    linkTo(updatedDay(update, forecast.today))}
            </p>
        );
    };
    return (
        <Notice>
            {tomorrow && (
                <p>
                    <TomorrowText tomorrow={tomorrow} />
                    {forecast && linkTo(dayAfter(forecast.today))}
                </p>
            )}
            {updating()}
            {followUp && (
                <p>
                    {followUp.email === "none"
                        ? t(
                              followUp.files_plan
                                  ? "tellWhoFilesThePlan"
                                  : "tellWhoUsesTheForecast",
                          )
                        : t(
                              followUp.email === "regular"
                                  ? "inTodaysEmail"
                                  : tomorrow === "unaffected"
                                    ? "updateOfTodayIfLarge"
                                    : "updateIfLarge",
                              { time: followUp.leaves_at ?? "" },
                          )}
                    {followUp.all_day_reaches && (
                        <>
                            {" "}
                            <AppLink href={settingsHref}>
                                {t("followTheDay")}
                            </AppLink>
                        </>
                    )}
                </p>
            )}
        </Notice>
    );
}
