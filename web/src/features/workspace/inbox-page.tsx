"use client";
import { useSearchParams } from "next/navigation";
import { OperationalInbox } from "@/features/inbox/operational-inbox";
import { routeId } from "@/lib/routes";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { useWorkspace } from "./workspace-shell";

export function InboxPage() {
    const { tenant } = useWorkspace();
    const { manage } = useWorkspaceCapabilities();
    const linked = routeId(useSearchParams().get("request") ?? undefined);
    return (
        <OperationalInbox
            key={`${tenant.id}:${manage}`}
            tenant={tenant}
            linked={linked}
        />
    );
}
