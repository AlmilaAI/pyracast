"use client";

import {
    useEffect,
    useId,
    useRef,
    useState,
    type ChangeEvent,
    type KeyboardEvent,
    type PointerEvent,
} from "react";
import styles from "./instrument.module.css";

type Touch = { id: number; x: number; y: number; m: 0 | 1 | 2; h?: number };
export type CommitSource = "pointer" | "keyboard";

type State = {
    t: Touch | null;
    p: number | null;
    aborted: boolean;
    raf: number | null;
    pend: number | null;
    v: number;
    main: HTMLElement | null;
    off: (() => void) | null;
};

const WIN = ["pointerdown", "pointerup", "pointercancel", "blur"] as const;

function clearDrag(s: State) {
    if (s.raf !== null) cancelAnimationFrame(s.raf);
    s.raf = s.pend = null;
    if (s.main) delete s.main.dataset.dragging;
    s.main = null;
}

function unlisten(s: State) {
    s.off?.();
    s.off = null;
}

export function DragRange({
    id: explicitId,
    label,
    name,
    min,
    max,
    step = 1,
    value,
    valueText,
    disabled,
    onChange,
    onCommit,
    onStart,
    onCancel,
    onPointerMove: onMove,
    className,
}: {
    id?: string;
    label: string;
    name?: string;
    min: number;
    max: number;
    step?: number;
    value: number;
    valueText?: string;
    disabled?: boolean;
    onChange: (value: number) => void;
    onCommit?: (value: number, via: CommitSource) => void;
    onStart?: () => void;
    onCancel?: () => void;
    onPointerMove?: (event: PointerEvent<HTMLInputElement>) => void;
    className?: string;
}) {
    const autoId = useId();
    const id = explicitId ?? autoId;
    const [live, setLive] = useState<number | null>(null);
    const ref = useRef<State>({
        t: null,
        p: null,
        aborted: false,
        raf: null,
        pend: null,
        v: value,
        main: null,
        off: null,
    });

    const end = (flush: boolean, via?: CommitSource) => {
        const s = ref.current;
        const pend = s.pend;
        clearDrag(s);
        unlisten(s);
        s.t = s.p = null;
        s.aborted = false;
        setLive(null);
        if (flush && pend !== null) {
            s.v = pend;
            onChange(pend);
        }
        if (flush && via) onCommit?.(s.v, via);
        else if (!flush) onCancel?.();
    };

    const poison = () => {
        const s = ref.current;
        s.aborted = true;
        s.t = null;
        clearDrag(s);
        setLive(null);
    };

    const watchWindow = () => {
        const s = ref.current;
        if (s.off) return;
        const onWin = (ev: Event) => {
            if (ev.type === "blur") return end(false);
            const pe = ev as globalThis.PointerEvent;
            if (ev.type === "pointerdown") {
                if (!pe.isPrimary || (s.p !== null && pe.pointerId !== s.p))
                    poison();
                return;
            }
            if (s.p !== null && pe.pointerId !== s.p) return;
            if (ev.type === "pointerup" && !s.aborted) {
                const t = s.t;
                if (t) {
                    if (!t.m && t.h !== undefined) s.pend = t.h;
                    end(t.m === 1 || (!t.m && t.h !== undefined), "pointer");
                } else end(true, "pointer");
            } else end(false);
        };
        for (const ev of WIN) window.addEventListener(ev, onWin, true);
        s.off = () => {
            for (const ev of WIN) window.removeEventListener(ev, onWin, true);
        };
    };

    const lock = (input: HTMLInputElement) => {
        const s = ref.current;
        const main = input.closest("main");
        if (!main || s.main === main) return;
        main.dataset.dragging = "";
        s.main = main;
        watchWindow();
    };

    const push = (next: number) => {
        const s = ref.current;
        s.pend = next;
        setLive(next);
        if (s.raf !== null) return;
        s.raf = requestAnimationFrame(() => {
            const pend = s.pend;
            s.raf = s.pend = null;
            if (pend !== null && !s.aborted) {
                s.v = pend;
                onChange(pend);
            }
        });
    };

    useEffect(() => {
        const s = ref.current;
        return () => {
            clearDrag(s);
            unlisten(s);
        };
    }, []);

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
            value={live ?? value}
            disabled={disabled}
            onPointerDown={(e: PointerEvent<HTMLInputElement>) => {
                const s = ref.current;
                if (!e.isPrimary) {
                    poison();
                    watchWindow();
                    return;
                }
                clearDrag(s);
                s.aborted = false;
                s.v = value;
                s.p = e.pointerId;
                s.t =
                    e.pointerType === "touch"
                        ? { id: e.pointerId, x: e.clientX, y: e.clientY, m: 0 }
                        : null;
                onStart?.();
                watchWindow();
            }}
            onPointerMove={(e: PointerEvent<HTMLInputElement>) => {
                onMove?.(e);
                const s = ref.current;
                if (!e.isPrimary) return poison();
                if (s.aborted) return;
                const t = s.t;
                if (!t) return e.buttons ? lock(e.currentTarget) : undefined;
                if (e.pointerId !== t.id || t.m) return;
                const dx = Math.abs(e.clientX - t.x);
                const dy = Math.abs(e.clientY - t.y);
                if (dx > 8 && dx >= 1.25 * dy) {
                    t.m = 1;
                    lock(e.currentTarget);
                    if (t.h !== undefined) push(t.h);
                } else if (dy >= 8) t.m = 2;
            }}
            onPointerCancel={() => end(false)}
            onLostPointerCapture={() => {
                if (ref.current.aborted) end(false);
            }}
            onBlur={() => end(false)}
            onKeyDown={(e: KeyboardEvent<HTMLInputElement>) => {
                if (e.key !== "Tab") {
                    if (!e.repeat) onStart?.();
                    ref.current.aborted = false;
                    ref.current.v = value;
                    lock(e.currentTarget);
                }
            }}
            onKeyUp={(e: KeyboardEvent<HTMLInputElement>) => {
                if (e.key !== "Tab") end(true, "keyboard");
            }}
            onChange={(e: ChangeEvent<HTMLInputElement>) => {
                const s = ref.current;
                if (s.aborted) return;
                const next = e.currentTarget.valueAsNumber;
                const t = s.t;
                if (t) {
                    if (t.m === 2) return;
                    if (!t.m) t.h = next;
                    else push(next);
                } else if (s.p !== null && s.main) push(next);
                else {
                    s.v = next;
                    onChange(next);
                }
            }}
        />
    );
}
