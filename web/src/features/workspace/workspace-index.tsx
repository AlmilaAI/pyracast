"use client";
import { routes } from "@/lib/routes";
import { Replace } from "./redirect";
import { useOptionalWorkspace } from "./workspace-shell";

export function WorkspaceIndex() {
    const tenant = useOptionalWorkspace();
    return tenant ? <Replace href={routes.portfolio(tenant.id)} /> : null;
}
