"use client";

import { useState } from "react";

type WashState = { id: number; active: boolean };

function prefersReducedMotion(): boolean {
    return (
        typeof window !== "undefined" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
}

export function useSettleWash() {
    const [wash, setWash] = useState<WashState>({ id: 0, active: false });
    function cancel() {
        setWash((current) =>
            current.active ? { ...current, active: false } : current,
        );
    }
    function trigger() {
        if (prefersReducedMotion()) {
            cancel();
            return;
        }
        setWash((current) => ({ id: current.id + 1, active: true }));
    }
    function clear(id: number) {
        setWash((current) =>
            current.id === id && current.active
                ? { ...current, active: false }
                : current,
        );
    }
    return { wash, trigger, clear, cancel };
}

export function SettleWash({
    wash,
    onClear,
}: {
    wash: WashState;
    onClear: (id: number) => void;
}) {
    if (!wash.active) return null;
    return (
        <span
            key={wash.id}
            aria-hidden="true"
            className="solar-settle-wash"
            onAnimationEnd={() => onClear(wash.id)}
        />
    );
}
