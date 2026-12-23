"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef } from "react";
import { ApiError } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { AppLink } from "./app-link";
import { Notice } from "./ui";

export type ForecastUpdateReceipt =
    components["schemas"]["ForecastUpdateImpactOutput"];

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

export function receiptForecastDate(
    receipt: ForecastUpdateReceipt,
    today: string,
): string {
    return today >= receipt.first_date && today <= receipt.last_date
        ? today
        : receipt.last_date;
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
    receipt,
    forecastHref,
}: {
    receipt: ForecastUpdateReceipt;
    forecastHref?: string;
}) {
    const t = useTranslations("ForecastUpdates");
    const format = useFormat();
    const first = format.day(receipt.first_date);
    const last = format.day(receipt.last_date);
    const text =
        receipt.first_date === receipt.last_date
            ? t("forecastUpdatingDay", { day: first })
            : t("forecastsUpdatingRange", { first, last });
    return (
        <Notice>
            {text}
            {forecastHref && (
                <>
                    {" "}
                    <AppLink href={forecastHref}>{t("viewForecast")}</AppLink>
                </>
            )}
        </Notice>
    );
}
