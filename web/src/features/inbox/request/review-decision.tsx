"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";
import { DisplayError } from "@/lib/api/errors";
import { serverTrim } from "@/lib/idempotency";
import { ActionForm, TextAreaField, formText } from "@/ui/form";
import type { Decision, useDecision } from "./decision";

function rejection(data: FormData) {
    return {
        action: "reject",
        body: { reason: serverTrim(formText(data, "reason")) },
    } as const;
}

export function ReviewDecision({
    decision: { answer, unanswered, repeats, decide },
    rejectable,
    approval,
}: {
    decision: ReturnType<typeof useDecision>;
    rejectable: boolean;
    approval: Decision | null;
}) {
    const t = useTranslations("ChangeRequests");
    const [rejecting, setRejecting] = useState(false);
    // The rejection reason as typed, kept while the rejection form is not shown.
    const [reason, setReason] = useState("");
    const form = useRef<HTMLDivElement>(null);
    useEffect(() => {
        if (rejecting) form.current?.querySelector("textarea")?.focus();
    }, [rejecting]);
    if (!rejectable) return null;
    const pending = answer.status === "awaited";
    const rejectionUnanswered = unanswered?.action === "reject";
    const formShown = rejecting || rejectionUnanswered;
    return (
        <div className="inbox-decisions">
            <div className="button-group">
                <button
                    className="button"
                    disabled={!approval}
                    onClick={() => {
                        if (approval) void decide(approval).catch(() => {});
                    }}
                >
                    {t("approve")}
                </button>
                <button
                    className="button secondary"
                    type="button"
                    aria-expanded={formShown}
                    disabled={pending}
                    onClick={() => setRejecting(!rejecting)}
                >
                    {t("reject")}
                </button>
            </div>
            <div hidden={!formShown} ref={form}>
                <ActionForm
                    permitted={!pending}
                    submit={t("sendRejection")}
                    variant="secondary"
                    unsaved={reason !== ""}
                    attempt={
                        rejectionUnanswered
                            ? { repeats: (data) => repeats(rejection(data)) }
                            : null
                    }
                    onEdit={(data) => setReason(formText(data, "reason"))}
                    onSubmit={async (data) => {
                        const sent = rejection(data);
                        if (!sent.body.reason)
                            throw new DisplayError(t("rejectReason"));
                        await decide(sent);
                        setReason("");
                    }}
                >
                    <TextAreaField
                        label={t("rejectReason")}
                        name="reason"
                        defaultValue={reason}
                        maxLength={500}
                        required
                    />
                </ActionForm>
            </div>
        </div>
    );
}
