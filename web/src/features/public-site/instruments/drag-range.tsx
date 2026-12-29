"use client";

import {
    useId,
    useRef,
    type ChangeEvent,
    type KeyboardEvent,
    type PointerEvent,
} from "react";
import styles from "./instrument.module.css";

const sidewaysPixels = 8;

// While a finger, a mouse or a key moves a value, the page follows it without
// transitions (`.walk` and `.hang` in the kit's stylesheet).
function follow(input: HTMLInputElement) {
    const main = input.closest("main");
    if (!main || "dragging" in main.dataset) return;
    main.dataset.dragging = "";
    const ends = ["pointerup", "pointercancel", "keyup", "blur"];
    const release = () => {
        delete main.dataset.dragging;
        for (const end of ends) window.removeEventListener(end, release);
    };
    for (const end of ends) window.addEventListener(end, release);
}

// A touch on a native range jumps before the browser knows whether the finger
// will scroll, so a touched value counts only after a sideways move or a tap.
function useSwipeSafe(onChange: (value: number) => void) {
    const touch = useRef<{ x: number; moved: boolean; held?: number }>(null);
    return {
        onPointerDown(event: PointerEvent) {
            touch.current =
                event.pointerType === "touch"
                    ? { x: event.clientX, moved: false }
                    : null;
        },
        onPointerMove(event: PointerEvent<HTMLInputElement>) {
            const state = touch.current;
            if (state && Math.abs(event.clientX - state.x) > sidewaysPixels)
                state.moved = true;
            if (state ? state.moved : event.buttons)
                follow(event.currentTarget);
        },
        onPointerUp() {
            const state = touch.current;
            touch.current = null;
            if (state && !state.moved && state.held !== undefined)
                onChange(state.held);
        },
        onPointerCancel() {
            touch.current = null;
        },
        onKeyDown(event: KeyboardEvent<HTMLInputElement>) {
            if (event.key !== "Tab") follow(event.currentTarget);
        },
        onChange(event: ChangeEvent<HTMLInputElement>) {
            const value = event.currentTarget.valueAsNumber;
            const state = touch.current;
            if (state && !state.moved) state.held = value;
            else onChange(value);
        },
    };
}

export function DragRange({
    label,
    name,
    min,
    max,
    step = 1,
    value,
    valueText,
    onChange,
    className,
}: {
    label: string;
    name?: string;
    min: number;
    max: number;
    step?: number;
    value: number;
    valueText?: string;
    onChange: (value: number) => void;
    className?: string;
}) {
    const id = useId();
    const handlers = useSwipeSafe(onChange);
    return (
        <input
            id={id}
            name={name ?? id}
            className={
                className ? `${styles.range} ${className}` : styles.range
            }
            type="range"
            aria-label={label}
            aria-valuetext={valueText}
            min={min}
            max={max}
            step={step}
            value={value}
            {...handlers}
        />
    );
}
