"use client";
import { useTranslations } from "next-intl";
import type { Tenant } from "@/lib/api";
import { useSessionState } from "@/lib/session-client";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { usePageTitle } from "@/ui/page-title";
import { InviteMember } from "./members/invite-member";
import { MarketParticipantSection } from "./members/market-participant-section";
import { MemberList } from "./members/member-list";
import { PendingInvitations } from "./members/pending-invitations";

export function WorkspaceMembers({
    tenant,
    tenantLabel,
    userId,
}: {
    tenant: Pick<Tenant, "id" | "name">;
    tenantLabel: string;
    userId: number;
}) {
    const t = useTranslations("WorkspaceMembers");
    const manage = useCanManageWorkspace();
    const { supportVisit } = useSessionState();
    usePageTitle(`${t("title")} · ${tenantLabel}`);
    return (
        <>
            <div className="page-heading">
                <div>
                    {supportVisit && <p className="eyebrow">{tenant.name}</p>}
                    <h1>{t("title")}</h1>
                </div>
            </div>
            {manage && <InviteMember tenantId={tenant.id} />}
            <MemberList tenantId={tenant.id} userId={userId} />
            <PendingInvitations tenantId={tenant.id} />
            <MarketParticipantSection tenantId={tenant.id} />
        </>
    );
}
