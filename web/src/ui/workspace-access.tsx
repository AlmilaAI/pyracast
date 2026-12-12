"use client";
import { createContext, useContext } from "react";

type Capabilities = {
    manage: boolean;
    write: boolean;
    propose: boolean;
    keep: boolean;
    download: boolean;
};

// A support visit gets the administrator's controls; the server decides whether a save passes.
export function capabilities(
    role: "admin" | "viewer" | undefined,
    visit: boolean,
    visitEditing = false,
): Capabilities {
    const manage = role === "admin";
    return {
        manage,
        write: manage && (!visit || visitEditing),
        propose: role === "viewer",
        keep: !visit,
        download: true,
    };
}

export const WorkspaceCapabilities = createContext(
    capabilities(undefined, false),
);
export function useWorkspaceCapabilities() {
    return useContext(WorkspaceCapabilities);
}

export function useCanManageWorkspace() {
    return useWorkspaceCapabilities().manage;
}
