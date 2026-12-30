import type {
    AckActionState,
    AcknowledgementRecord,
    AcknowledgementStatus,
    OutageCardRow,
} from "./outage-receipt-model";

export type Receipt =
    | { kind: "seen"; ack: AcknowledgementRecord }
    | { kind: "nobody"; stale: boolean }
    // The server holds a newer revision than the one shown.
    | { kind: "changed" }
    | { kind: "unknown" };

export const carriesReceipt = (outage: OutageCardRow) =>
    outage.acknowledgement?.revision_acknowledged === outage.revision;

/** What may be said, and so shared, about the shown revision's receipt. */
export function receiptOf(
    outage: OutageCardRow,
    action: AckActionState,
    read: {
        data?: {
            revision: number;
            acknowledgement_status: AcknowledgementStatus;
            results: readonly AcknowledgementRecord[];
        };
        error?: string;
        denied?: boolean;
    },
): Receipt {
    const { revision } = outage;
    const { data } = read;
    if (read.denied) return { kind: "unknown" };
    if (action.status === "conflict" || (data && data.revision > revision))
        return { kind: "changed" };
    const ack = action.status === "confirmed" ? action.ack : data?.results[0];
    if (ack?.revision_acknowledged === revision) return { kind: "seen", ack };
    if (
        !data ||
        data.revision !== revision ||
        read.error ||
        action.status === "sending" ||
        // The outage was read after its receipts were.
        carriesReceipt(outage)
    )
        return { kind: "unknown" };
    return { kind: "nobody", stale: data.acknowledgement_status === "stale" };
}
