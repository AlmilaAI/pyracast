"use client";
import type { ReactNode } from "react";
import { routes } from "@/lib/routes";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { Replace } from "./redirect";
import { useWorkspace } from "./workspace-shell";

export function AdminOnly({ children }: { children: ReactNode }) {
    const { tenant } = useWorkspace();
    return useWorkspaceCapabilities().manage ? (
        children
    ) : (
        <Replace href={routes.portfolio(tenant.id)} />
    );
}
