"use client";
import { useTranslations } from "next-intl";
import type { Tenant } from "@/lib/api";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { usePageTitle } from "@/ui/page-title";
import { SettingsHeading } from "./settings-heading";
import { InviteMember } from "./members/invite-member";
import { MemberList } from "./members/member-list";
import { PendingInvitations } from "./members/pending-invitations";
import { UnreachableAddresses } from "./members/unreachable-addresses";

export function WorkspaceMembers({
    tenant,
    tenantLabel,
    userId,
}: {
    tenant: Pick<Tenant, "id" | "name" | "plant_links">;
    tenantLabel: string;
    userId: number;
}) {
    const t = useTranslations("WorkspaceMembers");
    const manage = useCanManageWorkspace();
    usePageTitle(`${t("title")} · ${tenantLabel}`);
    return (
        <>
            {tenant.plant_links ? (
                <SettingsHeading tenant={tenant.id} members />
            ) : (
                <div className="page-heading">
                    <div>
                        <h1>{t("title")}</h1>
                    </div>
                </div>
            )}
            <UnreachableAddresses tenantId={tenant.id} />
            {manage && <InviteMember tenantId={tenant.id} />}
            <MemberList tenantId={tenant.id} userId={userId} />
            <PendingInvitations tenantId={tenant.id} />
        </>
    );
}
