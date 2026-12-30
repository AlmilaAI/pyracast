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
}: {
    plan: PlanColumn;
    held: boolean;
    trial: boolean;
    choice: string | null;
    date: string;
    description?: string;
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
                className="button secondary"
                disabled={busy || held || plan.kind !== "ready"}
                aria-describedby={description}
                onClick={() => void copy()}
            >
                {t(trial ? "copyTrialPlan" : "copyPlan")}
            </button>
            <span role="status" className="fine" aria-atomic="true">
                {feedback === "copied" &&
                    (choice !== null
                        ? t("trialPlanCopied", {
                              day: format.day(date),
                              choice,
                          })
                        : t("planCopied", { day: format.day(date) }))}
                {feedback === "failed" &&
                    `${t("copyPlanFailed")} ${t("priorPlan")}`}
            </span>
        </>
    );
}

export function PlanBlock({
    plan,
    zone,
    id,
}: {
    plan: PlanColumn;
    zone: string;
    id: string;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    if (plan.kind === "ready") return null;
    const slots = plan.kind === "missing" ? plan.slots : [];
    const first = slots[0];
    const time = format.intervals(
        zone,
        slots.map((s) => [s.start, s.end] as const),
    );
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
            {first && (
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
