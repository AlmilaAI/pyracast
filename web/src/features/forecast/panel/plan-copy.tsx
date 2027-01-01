"use client";
import { useTranslations } from "next-intl";
import { useState, useSyncExternalStore } from "react";
import { useFormat } from "@/lib/format/use-format";
import { focusTableCell } from "@/ui/scroll-region";
import { forecastGapId, type PlanColumn } from "../day-forecast";

// A browser write cannot be cancelled, even if the initiating view has gone away.
let writing = false;
const listeners = new Set<() => void>();
function subscribe(listener: () => void) {
    listeners.add(listener);
    return () => {
        listeners.delete(listener);
    };
}
function setWriting(value: boolean) {
    writing = value;
    for (const notify of listeners) notify();
}

export function PlanCopy({
    plan,
    held,
    trial,
    choice,
    date,
    description,
    primary = false,
    offerPrices,
}: {
    plan: PlanColumn;
    held: boolean;
    trial: boolean;
    choice: string | null;
    date: string;
    description?: string;
    primary?: boolean;
    offerPrices?: string;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const busy = useSyncExternalStore(
        subscribe,
        () => writing,
        () => false,
    );
    const [feedback, setFeedback] = useState<"idle" | "copied" | "failed">(
        "idle",
    );
    if (busy && feedback !== "idle") setFeedback("idle");
    async function copy() {
        if (held || writing || plan.kind !== "ready") return;
        setWriting(true);
        setFeedback("idle");
        try {
            await navigator.clipboard.writeText(plan.text);
            setFeedback("copied");
        } catch {
            setFeedback("failed");
        } finally {
            setWriting(false);
        }
    }
    return (
        <>
            <button
                type="button"
                className={`button ${primary ? "primary" : "secondary"}`}
                disabled={busy || held || plan.kind !== "ready"}
                aria-describedby={description}
                onClick={() => void copy()}
            >
                {t(
                    offerPrices
                        ? "copyOffer"
                        : trial
                          ? "copyTrialPlan"
                          : "copyPlan",
                )}
            </button>
            <span aria-live="polite" aria-atomic="true">
                {feedback !== "idle" && (
                    <span className="fine">
                        {feedback === "failed"
                            ? offerPrices
                                ? t("copyPlanFailed")
                                : `${t("copyPlanFailed")} ${t("priorPlan")}`
                            : offerPrices
                              ? t("offerCopied", { prices: offerPrices })
                              : choice !== null
                                ? t("trialPlanCopied", {
                                      day: format.day(date),
                                      choice,
                                  })
                                : t("planCopied", { day: format.day(date) })}
                    </span>
                )}
            </span>
        </>
    );
}

export function PlanBlock({
    plan,
    time,
    canJump,
    id,
}: {
    plan: PlanColumn;
    time: (value: string) => string;
    canJump: boolean;
    id: string;
}) {
    const t = useTranslations("Forecast");
    if (plan.kind === "ready") return null;
    const slots = plan.kind === "missing" ? plan.slots : [];
    const first = slots[0];
    return (
        <p id={id} className="fine">
            {first
                ? t("copyPlanMissing", {
                      interval: `${time(first.start)}–${time(first.end)}`,
                  })
                : t(
                      plan.kind === "clock"
                          ? "planClock"
                          : plan.kind === "daylight"
                            ? "planDaylight"
                            : "planUnavailable",
                  )}
            {slots.length > 1 &&
                ` ${t("moreMissing", { count: slots.length - 1 })}`}{" "}
            {t("priorPlan")}
            {first && canJump && (
                <>
                    {" "}
                    <a
                        href={`#${forecastGapId(first.start)}`}
                        onClick={(event) => {
                            event.preventDefault();
                            focusTableCell(forecastGapId(first.start));
                        }}
                    >
                        {t("goToMissing")}
                    </a>
                </>
            )}
        </p>
    );
}
