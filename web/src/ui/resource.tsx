"use client";
import type { ReactNode } from "react";
import type { Loaded } from "@/lib/api/query";
import { resourceState } from "./resource-state";
import { ReadFailed, RefreshFailed } from "./ui";

export function Resource<T>({
    resource,
    loading,
    showRefreshError = true,
    children,
}: {
    resource: Loaded<T>;
    loading: string;
    showRefreshError?: boolean;
    children: (data: T) => ReactNode;
}) {
    const state = resourceState(resource);
    if (state.status === "loading") return <p role="status">{loading}</p>;
    if (state.status === "failed") return <ReadFailed resource={resource} />;
    return (
        <>
            {showRefreshError && <RefreshFailed resource={resource} />}
            {children(state.data)}
        </>
    );
}
