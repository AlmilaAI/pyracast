"use client";
import { useSyncExternalStore } from "react";

const VERSION_URL = "/app/version/";
const POLL_INTERVAL_MS = 5 * 60_000;
const REQUEST_TIMEOUT_MS = 10_000;
const CURRENT_BUILD = process.env.NEXT_PUBLIC_APP_BUILD ?? "";

let readyBuild: string | null = null;
let modalOpen = false;
let slots = 0;
let activeRequest: { id: number; controller: AbortController } | null = null;
let nextRequestId = 0;
const listeners = new Set<() => void>();

function notify() {
    for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
    listeners.add(listener);
    return () => {
        listeners.delete(listener);
    };
}

function syncModal() {
    const open = document.querySelector("dialog:modal") !== null;
    if (open === modalOpen) return;
    modalOpen = open;
    notify();
}

async function fetchServedBuild(signal: AbortSignal) {
    try {
        const response = await fetch(VERSION_URL, {
            cache: "no-store",
            credentials: "same-origin",
            redirect: "error",
            signal,
        });
        if (signal.aborted || !response.ok) return null;
        const data: unknown = await response.json();
        if (signal.aborted) return null;
        const build =
            typeof data === "object" &&
            data !== null &&
            "build" in data &&
            typeof data.build === "string"
                ? data.build.trim()
                : "";
        return build || null;
    } catch {
        return null;
    }
}

async function checkForRelease(supersede = false) {
    if (!CURRENT_BUILD) return;
    if (activeRequest !== null) {
        if (!supersede) return;
        activeRequest.controller.abort();
        activeRequest = null;
    }
    const id = ++nextRequestId;
    const controller = new AbortController();
    activeRequest = { id, controller };
    const timeout = window.setTimeout(
        () => controller.abort(),
        REQUEST_TIMEOUT_MS,
    );
    try {
        const served = await fetchServedBuild(controller.signal);
        if (activeRequest?.id !== id || !served) return;
        if (served === CURRENT_BUILD) {
            if (readyBuild !== null) {
                readyBuild = null;
                notify();
            }
            return;
        }
        syncModal();
        if (readyBuild !== served) {
            readyBuild = served;
            notify();
        }
    } finally {
        window.clearTimeout(timeout);
        if (activeRequest?.id === id) activeRequest = null;
    }
}

// Asks now instead of at the next poll.
export async function newerReleaseServed() {
    await checkForRelease(true);
    return isReleaseReady();
}

function onVisibilityChange() {
    if (document.visibilityState === "visible") void checkForRelease(true);
}

export function isReleaseReady() {
    return readyBuild !== null;
}

// 0 = up to date, 1 = newer release waiting on a modal dialog, 2 = visible in slot, 3 = visible in fallback.
export function useReleasePhase() {
    return useSyncExternalStore(
        subscribe,
        () => (readyBuild === null ? 0 : modalOpen ? 1 : slots > 0 ? 2 : 3),
        () => 0,
    );
}

export function claimNoticeSlot() {
    slots++;
    notify();
    return () => {
        slots--;
        notify();
    };
}

export function watchReleases() {
    syncModal();
    const observer = document.body ? new MutationObserver(syncModal) : null;
    observer?.observe(document.body, {
        subtree: true,
        childList: true,
        attributes: true,
        attributeFilter: ["open"],
    });
    document.addEventListener("visibilitychange", onVisibilityChange);
    const timer = window.setInterval(() => {
        if (document.visibilityState === "visible") void checkForRelease();
    }, POLL_INTERVAL_MS);
    return () => {
        observer?.disconnect();
        document.removeEventListener("visibilitychange", onVisibilityChange);
        window.clearInterval(timer);
        if (activeRequest !== null) {
            activeRequest.controller.abort();
            activeRequest = null;
        }
    };
}
