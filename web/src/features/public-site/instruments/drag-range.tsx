"use client";

import { useRef, type ChangeEvent, type PointerEvent } from "react";
import styles from "./instrument.module.css";

const sidewaysPixels = 8;

// A touch on a native range jumps before the browser knows whether the finger
// will scroll, so a touched value counts only after a sideways move or a tap.
export function useSwipeSafe(onChange: (value: number) => void) {
    const touch = useRef<{ x: number; moved: boolean; held?: number }>(null);
    return {
        onPointerDown(event: PointerEvent) {
            touch.current =
                event.pointerType === "touch"
                    ? { x: event.clientX, moved: false }
                    : null;
        },
        onPointerMove(event: PointerEvent) {
            const state = touch.current;
            if (state && Math.abs(event.clientX - state.x) > sidewaysPixels)
                state.moved = true;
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
    min,
    max,
    step = 1,
    value,
    valueText,
    onChange,
    className,
}: {
    label: string;
    min: number;
    max: number;
    step?: number;
    value: number;
    valueText?: string;
    onChange: (value: number) => void;
    className?: string;
}) {
    const handlers = useSwipeSafe(onChange);
    return (
        <input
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
