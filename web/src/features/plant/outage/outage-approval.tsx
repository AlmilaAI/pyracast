"use client";
import { useTranslations } from "next-intl";
import { PendingApproval } from "@/features/inbox/pending-approval";
import type { ApprovalLink } from "./loss-placement";

export function OutageApproval({
    link,
    title,
    tenantId,
}: {
    link: ApprovalLink;
    title: string;
    tenantId: number;
}) {
    const t = useTranslations("ChangeRequests");
    const { requestId, purpose } = link;
    const subject =
        purpose === "single"
            ? title
            : t(purpose === "return" ? "returnSubject" : "otherChangeSubject", {
                  title,
              });
    return (
        <>
            {purpose !== "single" && (
                <p>
                    {t(
                        purpose === "return"
                            ? "returnProposalLabel"
                            : "otherChangeProposalLabel",
                    )}
                </p>
            )}
            <PendingApproval
                tenantId={tenantId}
                requestId={requestId}
                subject={subject}
            />
        </>
    );
}
