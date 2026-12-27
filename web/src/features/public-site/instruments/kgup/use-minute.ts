"use client";

import { useSyncExternalStore } from "react";

const minute = 60_000;

function subscribe(tick: () => void) {
    let timer: number;
    function refresh() {
        window.clearTimeout(timer);
        tick();
        timer = window.setTimeout(refresh, minute - (Date.now() % minute));
    }
    refresh();
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("pageshow", refresh);
    return () => {
        window.clearTimeout(timer);
        document.removeEventListener("visibilitychange", refresh);
        window.removeEventListener("pageshow", refresh);
    };
}
const current = () => Math.floor(Date.now() / minute);

// The present minute; the server's own until the page is ready.
export function useMinute(served: number) {
    return new Date(
        useSyncExternalStore(subscribe, current, () => served) * minute,
    );
}
