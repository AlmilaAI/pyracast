"use client";
import { useTranslations } from "next-intl";
import type { components } from "@/lib/schema";
import { useFormat } from "@/lib/format/use-format";
import { useLabel } from "@/ui/vocabulary";
type Outcome = Pick<
    components["schemas"]["ReminderDeliveryOutput"],
    "scheduled_for" | "status" | "last_error"
>;

export function ReminderOutcome({
    outcome,
    timezone,
}: {
    outcome: Outcome;
    timezone: string;
}) {
    const t = useTranslations("Reminders");
    const format = useFormat();
    const label = useLabel();
    const reason =
        outcome.last_error &&
        label("NotificationDeliveryError", outcome.last_error);
    if (reason && outcome.last_error === "provisional_forecast") return reason;
    const line = t("lastEmail", {
        status: label("NotificationDeliveryStatus", outcome.status),
        scheduled: format.time(outcome.scheduled_for, timezone),
    });
    return reason ? `${line}. ${reason}` : line;
}
