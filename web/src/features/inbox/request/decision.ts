import { useState } from "react";
import { api } from "@/lib/api/client";
import { ApiError, UnconfirmedError } from "@/lib/api/errors";
import { useAttempt } from "@/lib/idempotency";
import {
    forecastUpdateReceipt,
    type ForecastUpdateReceipt,
} from "@/ui/forecast-update-feedback";

export type Decision =
    | { action: "approve"; body: { review_fingerprint: string } }
    | { action: "reject"; body: { reason: string } }
    | { action: "withdraw" | "seen"; body: null };
type Action = Decision["action"];
export type OnDecided = (
    action: Action | null,
    forecastUpdate?: ForecastUpdateReceipt | null,
) => void;

type Answer =
    | { status: "none" }
    | { status: "awaited" }
    | { status: "refused"; action: Action; error: unknown };

export async function sendDecision(
    path: { tenant_id: number; request_id: number },
    { action, body }: Decision,
): Promise<ForecastUpdateReceipt | null> {
    if (action === "approve") {
        const approved = await api.post(
            "/api/tenants/{tenant_id}/change-requests/{request_id}/approve/",
            { path, body },
        );
        return forecastUpdateReceipt(approved, {
            tenant_id: path.tenant_id,
            region_id: approved.region_id,
        });
    }
    if (action === "reject")
        await api.post(
            "/api/tenants/{tenant_id}/change-requests/{request_id}/reject/",
            { path, body },
        );
    else
        await api.post(
            `/api/tenants/{tenant_id}/change-requests/{request_id}/${action}/`,
            { path },
        );
    return null;
}

export function useDecision(
    path: { tenant_id: number; request_id: number },
    reload: () => Promise<unknown>,
    onDecided: OnDecided,
) {
    const [answer, setAnswer] = useState<Answer>({ status: "none" });
    const attempt = useAttempt<Decision>();
    // The review whose approval was refused; it cannot be approved until the request was read again.
    const [refusedReview, setRefusedReview] = useState<string | null>(null);
    async function decide(decision: Decision) {
        if (answer.status === "awaited") return;
        const sending = attempt.next(decision);
        setAnswer({ status: "awaited" });
        try {
            const forecastUpdate = await sendDecision(path, decision);
            attempt.settle(sending);
            setAnswer({ status: "none" });
            onDecided(decision.action, forecastUpdate);
        } catch (error) {
            attempt.settle(sending, error);
            if (error instanceof UnconfirmedError) {
                setAnswer({ status: "none" });
                void reload().catch(() => undefined);
            } else {
                if (
                    decision.action === "approve" &&
                    !(error instanceof ApiError && error.status === 429)
                )
                    setRefusedReview(decision.body.review_fingerprint);
                setAnswer({
                    status: "refused",
                    action: decision.action,
                    error,
                });
            }
            throw error;
        }
    }
    function readAgain() {
        setAnswer({ status: "none" });
        void reload().then(
            () =>
                setRefusedReview((held) =>
                    held === refusedReview ? null : held,
                ),
            () => {},
        );
    }
    return {
        answer,
        unanswered: attempt.outstanding,
        repeats: attempt.repeats,
        refusedReview,
        decide,
        readAgain,
    };
}
