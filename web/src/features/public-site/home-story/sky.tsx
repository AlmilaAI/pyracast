"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { paintField } from "./field";

// Fraction of the sticky travel left at the plan, the eight hours and the bill.
const thresholds = [0.8, 0.57, 0.52, 0.47, 0.42, 0.37, 0.32, 0.27, 0.22, 0.18];

export function Stage({
    date,
    children,
}: {
    date: string;
    children: ReactNode;
}) {
    const track = useRef<HTMLDivElement>(null);
    const field = useRef<HTMLCanvasElement>(null);
    const sun = useRef<HTMLCanvasElement>(null);
    const [chapter, show] = useState("forecast");
    useEffect(() => {
        let dispose: (() => void) | undefined;
        // Extend only below the viewport so the top edge measures the travel.
        const observer = new IntersectionObserver(
            (entries) => {
                const entry = entries.at(-1)!;
                if (!field.current || !sun.current) return;
                dispose ??= paintField(field.current, sun.current, date);
                const step = thresholds.filter(
                    (value) => entry.intersectionRatio < value,
                ).length;
                if (step < 2) show(step ? "plan" : "forecast");
                else if (step === thresholds.length) show("bill");
                else {
                    show("weather");
                    sun.current.parentElement!.style.transform = `translateX(${(step - 1.5) * 12.5}%)`;
                }
            },
            { rootMargin: "0px 0px 2200px", threshold: thresholds },
        );
        observer.observe(track.current!);
        return () => {
            observer.disconnect();
            dispose?.();
        };
    }, [date]);
    return (
        <>
            <div ref={track} className="day-track" aria-hidden="true" />
            <div className="day-stage" data-scene={chapter}>
                <div className="day-ground" aria-hidden="true">
                    <canvas ref={field} />
                </div>
                <div className="day-sun" aria-hidden="true">
                    <canvas ref={sun} width="180" height="180" />
                </div>
                {children}
            </div>
        </>
    );
}
