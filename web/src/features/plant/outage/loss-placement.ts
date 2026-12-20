import { partialReturnOpen } from "@/lib/outage-days";
import { isPartial } from "@/lib/outages";
import type { components } from "@/lib/schema";
import type { ForecastUpdateReceipt } from "@/ui/forecast-update-feedback";
import type { OutageChange, OutageRow, OutageScreen } from "./model";

export type OpenLossQuestion =
    components["schemas"]["OpenLossQuestionKindEnum"];

export type ApprovalLink = {
    requestId: number;
    purpose: "single" | "return" | "other";
};

type Placement = {
    upper:
        | { kind: "waiting_return"; link: ApprovalLink }
        | {
              kind: "question";
              question: OpenLossQuestion;
              link: ApprovalLink | null;
              returnHeld: boolean;
          }
        | null;
    card: {
        showResolveAction: boolean;
        link: ApprovalLink | null;
        restingUntil: string | null;
    };
};

export function openLossPlacement(
    row: OutageRow,
    {
        propose,
        hasCard,
        timezone,
        today,
    }: {
        propose: boolean;
        hasCard: boolean;
        timezone: string;
        today?: string;
    },
): Placement {
    const general = propose ? row.pending_request_id : null;
    const link: ApprovalLink | null =
        general == null ? null : { requestId: general, purpose: "single" };
    if (row.status !== "active" || !isPartial(row.effect))
        return {
            upper: null,
            card: {
                showResolveAction: row.status === "active",
                link,
                restingUntil: null,
            },
        };

    const restingUntil =
        row.open_loss_question == null ? row.open_loss_next_ask_on : null;
    const pending = propose ? row.pending_return_request_id : null;
    if (pending != null) {
        const dual = hasCard && general != null && general !== pending;
        return {
            upper: {
                kind: "waiting_return",
                link: {
                    requestId: pending,
                    purpose: dual ? "return" : "single",
                },
            },
            card: {
                showResolveAction: false,
                link: dual ? { requestId: general, purpose: "other" } : null,
                restingUntil,
            },
        };
    }

    if (row.open_loss_question == null)
        return {
            upper: null,
            card: {
                showResolveAction: partialReturnOpen(
                    row.starts_at,
                    timezone,
                    today,
                ),
                link,
                restingUntil,
            },
        };

    return {
        upper: {
            kind: "question",
            question: row.open_loss_question,
            link,
            returnHeld: !!link,
        },
        card: { showResolveAction: false, link: null, restingUntil: null },
    };
}

export type Proposal = {
    id: number;
    status: NonNullable<OutageScreen["receipt"]>;
};

export type ReturnOutcome = { targetId: number; title: string } & (
    | { kind: "direct"; forecastUpdate?: ForecastUpdateReceipt | null }
    | { kind: "proposal"; requestId: number; status: Proposal["status"] }
);

export function classifyReturnChange(
    change: OutageChange,
    proposal: Proposal | null,
    forecastUpdate: ForecastUpdateReceipt | null = null,
): ReturnOutcome | null {
    if (
        change.action !== "resolve" &&
        !(change.action === "update" && change.values.ends_at != null)
    )
        return null;
    const { outage } = change;
    if (outage.status !== "active" || !isPartial(outage.effect)) return null;
    const targetId = outage.id;
    if (proposal)
        return {
            kind: "proposal",
            targetId,
            title: outage.title,
            requestId: proposal.id,
            status: proposal.status,
        };
    const title = change.action === "update" ? change.values.title.trim() : "";
    return {
        kind: "direct",
        targetId,
        title: title || outage.title,
        forecastUpdate,
    };
}
