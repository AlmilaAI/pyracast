"use client";
import { useSyncExternalStore } from "react";
import { allowUnload, unsavedWork } from "./leave-guard";
import { reloadPage } from "./on-demand";

const VERSION_URL = "/app/version/";
const POLL_INTERVAL_MS = 5 * 60_000;
const RELOADED_KEY = "pyracast.releaseReloaded";
const CURRENT_BUILD = process.env.NEXT_PUBLIC_APP_BUILD ?? "";

let readyBuild: string | null = null;
let blockers = 0;
let checking = false;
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

function isProtected() {
    return unsavedWork() || blockers > 0;
}

function readReloaded() {
    try {
        return window.sessionStorage.getItem(RELOADED_KEY);
    } catch {
        return null;
    }
}

function markReloaded(build: string) {
    try {
        window.sessionStorage.setItem(RELOADED_KEY, build);
        return true;
    } catch {
        return false;
    }
}

function clearReloaded() {
    try {
        window.sessionStorage.removeItem(RELOADED_KEY);
    } catch {
        return;
    }
}

async function fetchServedBuild() {
    try {
        const response = await fetch(VERSION_URL, {
            cache: "no-store",
            credentials: "same-origin",
            redirect: "error",
        });
        if (!response.ok) return null;
        const data: unknown = await response.json();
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

function tryAutoReload(target: string) {
    if (isProtected() || readReloaded() === target || !markReloaded(target))
        return false;
    reloadPage();
    return true;
}

async function checkForRelease() {
    if (!CURRENT_BUILD || checking) return;
    checking = true;
    try {
        const served = await fetchServedBuild();
        if (!served) return;
        if (served === CURRENT_BUILD) {
            if (readReloaded() === CURRENT_BUILD) clearReloaded();
            if (readyBuild !== null) {
                readyBuild = null;
                notify();
            }
            return;
        }
        if (tryAutoReload(served)) return;
        if (readyBuild !== served) {
            readyBuild = served;
            notify();
        }
    } finally {
        checking = false;
    }
}

function onVisibilityChange() {
    if (document.visibilityState === "visible") void checkForRelease();
    else if (readyBuild !== null) tryAutoReload(readyBuild);
}

export function blockAutoReload() {
    let active = true;
    blockers++;
    return () => {
        if (!active) return;
        active = false;
        blockers--;
    };
}

export function openFilePicker(input: HTMLInputElement | null) {
    if (!input) return;
    const release = blockAutoReload();
    input.addEventListener("change", release, { once: true });
    input.addEventListener("cancel", release, { once: true });
    input.click();
}

export function useReleaseReady() {
    return useSyncExternalStore(
        subscribe,
        () => readyBuild !== null,
        () => false,
    );
}

export function watchReleases() {
    document.addEventListener("visibilitychange", onVisibilityChange);
    const timer = window.setInterval(
        () => void checkForRelease(),
        POLL_INTERVAL_MS,
    );
    return () => {
        document.removeEventListener("visibilitychange", onVisibilityChange);
        window.clearInterval(timer);
    };
}

export function reloadForRelease() {
    allowUnload();
    if (readyBuild) markReloaded(readyBuild);
    reloadPage();
}
