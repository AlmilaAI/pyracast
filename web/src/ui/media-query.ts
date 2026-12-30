"use client";
import { useCallback, useSyncExternalStore } from "react";

export function useMediaQuery(query: string): boolean {
    const subscribe = useCallback(
        (changed: () => void) => {
            const media = window.matchMedia(query);
            media.addEventListener("change", changed);
            return () => media.removeEventListener("change", changed);
        },
        [query],
    );
    return useSyncExternalStore(
        subscribe,
        () => window.matchMedia(query).matches,
        () => false,
    );
}
