"use client";
import { AdminOnly } from "./admin-only";
import { WorkspaceMembers } from "./workspace-members";
import { useWorkspace } from "./workspace-shell";

export function MembersPage() {
    const { tenant, tenantLabel, user } = useWorkspace();
    return (
        <AdminOnly>
            <WorkspaceMembers
                key={tenant.id}
                tenant={tenant}
                tenantLabel={tenantLabel}
                userId={user.id}
            />
        </AdminOnly>
    );
}
