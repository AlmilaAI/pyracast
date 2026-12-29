import { returnOpen } from "@/lib/outage-days";
import { isCheckedLoss } from "@/lib/outages";
import type { components } from "@/lib/schema";
import type { ForecastUpdateReceipt } from "@/ui/forecast-update-feedback";
import type {
    NamedOutage,
    OutageChange,
    OutageRow,
    OutageScreen,
} from "./model";
import type { OutageCardRow } from "./outage-receipt-model";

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
              kind: "loss";
              question: OpenLossQuestion | null;
              link: ApprovalLink | null;
              returnHeld: boolean;
          }
        | null;
    card: {
        showResolveAction: boolean;
        link: ApprovalLink | null;
    };
};

// An outage whose stated end has come is asked about although it counts as ended.
export function isAskedAbout(row: OutageCardRow): boolean {
    return (
        isCheckedLoss(row.effect) &&
        (row.status === "active" || row.open_loss_question === "ran_over")
    );
}

export function returnActionKey(
    effect: OutageRow["effect"],
): "productionResumed" | "backInService" | "limitLifted" {
    if (effect === "grid_limit") return "limitLifted";
    return effect === "plant_stopped" ? "productionResumed" : "backInService";
}

export function openLossPlacement(
    row: OutageCardRow,
    {
        propose,
        hasCard,
    }: {
        propose: boolean;
        hasCard: boolean;
    },
): Placement {
    const general = propose ? row.pending_request_id : null;
    const link: ApprovalLink | null =
        general == null ? null : { requestId: general, purpose: "single" };
    if (!isAskedAbout(row))
        return {
            upper: null,
            card: {
                showResolveAction: row.status === "active",
                link,
            },
        };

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
            },
        };
    }

    if (row.open_loss_question == null && hasCard)
        return {
            upper: null,
            card: {
                showResolveAction: returnOpen(row),
                link,
            },
        };

    return {
        upper: {
            kind: "loss",
            question: row.open_loss_question,
            link,
            returnHeld: !!link,
        },
        card: { showResolveAction: false, link: null },
    };
}

export type Proposal = {
    id: number;
    status: NonNullable<OutageScreen["receipt"]>;
};

export type ReturnOutcome = { targetId: number; outage: NamedOutage } & (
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
    if (outage.status !== "active" || !isCheckedLoss(outage.effect))
        return null;
    return returnOutcome(change, proposal, forecastUpdate);
}

export function returnOutcome(
    change: Extract<OutageChange, { action: "resolve" } | { action: "update" }>,
    proposal: Proposal | null,
    forecastUpdate: ForecastUpdateReceipt | null,
): ReturnOutcome {
    const { outage } = change;
    const targetId = outage.id;
    if (proposal)
        return {
            kind: "proposal",
            targetId,
            outage,
            requestId: proposal.id,
            status: proposal.status,
        };
    return {
        kind: "direct",
        targetId,
        outage: change.action === "update" ? change.values : outage,
        forecastUpdate,
    };
}
