"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef } from "react";
import { ApiError } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { routes } from "@/lib/routes";
import { AppLink } from "./app-link";
import { Notice } from "./ui";

type Schemas = components["schemas"];

// What a saved outage change does to the forecast, and which email tells of it today.
export type ForecastUpdateReceipt = {
    update: Schemas["ForecastUpdateImpactOutput"] | null;
    followUp: Schemas["ChangeFollowUpOutput"] | null;
    settingsHref: string;
};

export function forecastUpdateReceipt(
    saved: Pick<
        Schemas["IncidentOutput"],
        "forecast_update" | "change_follow_up"
    >,
    { tenant_id, region_id }: { tenant_id: number; region_id: number },
): ForecastUpdateReceipt | null {
    const update = saved.forecast_update ?? null;
    const followUp = saved.change_follow_up ?? null;
    return update || followUp
        ? {
              update,
              followUp,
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
    update: NonNullable<ForecastUpdateReceipt["update"]>,
    today: string,
): string {
    return today >= update.first_date && today <= update.last_date
        ? today
        : update.last_date;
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
    receipt: { update, followUp, settingsHref },
    forecast,
}: {
    receipt: ForecastUpdateReceipt;
    // Left out where the forecast is already on the screen.
    forecast?: { today: string; href: (date: string) => string };
}) {
    const t = useTranslations("ForecastUpdates");
    const format = useFormat();
    const updating = () => {
        if (!update) return null;
        const first = format.day(update.first_date);
        const last = format.day(update.last_date);
        return (
            <p>
                {update.first_date === update.last_date
                    ? t("forecastUpdatingDay", { day: first })
                    : t("forecastsUpdatingRange", { first, last })}
                {forecast && (
                    <>
                        {" "}
                        <AppLink
                            href={forecast.href(
                                updatedDay(update, forecast.today),
                            )}
                        >
                            {t("viewForecast")}
                        </AppLink>
                    </>
                )}
            </p>
        );
    };
    return (
        <Notice>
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
                                  : "updateIfLarge",
                              { time: followUp.leaves_by ?? "" },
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
