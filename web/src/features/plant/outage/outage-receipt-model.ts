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

export type OutageCardRow = Omit<
    OutageRow,
    "acknowledgement_status" | "acknowledgement"
> &
    Partial<Pick<OutageRow, "acknowledgement_status" | "acknowledgement">>;

export type OutageCardReceipt =
    | { kind: "none" }
    | { kind: "pending" }
    | { kind: "stale" }
    | {
          kind: "acknowledged";
          name: string;
          acknowledgedAt: string;
          isRevisionAuthor: boolean;
      }
    | { kind: "unavailable" };

export function outageCardReceipt(outage: OutageCardRow): OutageCardReceipt {
    if (outage.status === "cancelled") {
        return { kind: "none" };
    }
    const status = outage.acknowledgement_status;
    const ack = outage.acknowledgement;
    if (status === "acknowledged") {
        if (
            ack &&
            ack.revision_acknowledged === outage.revision &&
            typeof ack.acknowledged_by?.name === "string" &&
            ack.acknowledged_by.name.trim().length > 0 &&
            typeof ack.acknowledged_at === "string" &&
            Number.isFinite(Date.parse(ack.acknowledged_at))
        ) {
            return {
                kind: "acknowledged",
                name: ack.acknowledged_by.name,
                acknowledgedAt: ack.acknowledged_at,
                isRevisionAuthor: ack.is_revision_author === true,
            };
        }
        return { kind: "unavailable" };
    }
    if (status === "pending" || status === "stale") {
        if (!("acknowledgement" in outage) || ack !== null) {
            return { kind: "unavailable" };
        }
        if (outage.status === "resolved") {
            return { kind: "none" };
        }
        return { kind: status };
    }
    return { kind: "unavailable" };
}

const MARKET_TIMEZONE = "Europe/Istanbul";
const ONE_HOUR_MS = 60 * 60 * 1000;

export function dbpDeadlineOf(outage: OutageCardRow): DbpDeadline {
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
