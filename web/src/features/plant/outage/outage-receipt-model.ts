import { formatClock } from "@/lib/format/time";
import type { components } from "@/lib/schema";
import type { OutageRow } from "./model";

export type AcknowledgementRecord =
    components["schemas"]["IncidentAcknowledgementOutput"];
export type AcknowledgementStatus =
    components["schemas"]["AcknowledgementStatusEnum"];

export type DbpDeadline =
    | { kind: "deadline"; clock: string; iso: string }
    | { kind: "aggregator" }
    | { kind: "planned" }
    | { kind: "none" };

export type AckActionState =
    | { status: "idle" }
    | { status: "sending"; revision: number }
    | { status: "confirmed"; revision: number; ack: AcknowledgementRecord }
    | { status: "closed"; revision: number; message: string }
    | { status: "conflict"; revision: number; message: string }
    | { status: "forbidden"; revision: number; message: string }
    | { status: "uncertain"; revision: number; message: string }
    | { status: "error"; revision: number; message: string };

export type CopyFeedback = "idle" | "copied" | "failed";

const MARKET_TIMEZONE = "Europe/Istanbul";
const ONE_HOUR_MS = 60 * 60 * 1000;

export function dbpDeadlineOf(outage: OutageRow): DbpDeadline {
    const notice = outage.dbp_notice;
    if (!notice) return { kind: "none" };
    if (notice.filer === "aggregator") return { kind: "aggregator" };
    if (notice.planned) return { kind: "planned" };
    const startMs = Date.parse(outage.starts_at);
    if (!Number.isFinite(startMs)) return { kind: "none" };
    const deadlineIso = new Date(startMs + ONE_HOUR_MS).toISOString();
    return {
        kind: "deadline",
        iso: deadlineIso,
        clock: formatClock(deadlineIso, MARKET_TIMEZONE),
    };
}

export function buildWhatsappSummary({
    plantName,
    title,
    periodLabel,
    periodValue,
    deadlineLabel,
    deadlineValue,
    impactLabel,
    impactValue,
    receiptLabel,
    receiptValue,
    boundaryNote,
}: {
    plantName: string;
    title: string;
    periodLabel: string;
    periodValue: string;
    deadlineLabel?: string;
    deadlineValue?: string;
    impactLabel: string;
    impactValue: string;
    receiptLabel: string;
    receiptValue: string;
    boundaryNote: string;
}): string {
    const lines = [`${plantName} — ${title}`, `${periodLabel}: ${periodValue}`];
    if (deadlineLabel && deadlineValue) {
        lines.push(`${deadlineLabel}: ${deadlineValue}`);
    }
    lines.push(`${impactLabel}: ${impactValue}`);
    lines.push(`${receiptLabel}: ${receiptValue}`);
    lines.push(boundaryNote);
    return lines.join("\n");
}
