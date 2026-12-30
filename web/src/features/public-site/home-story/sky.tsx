"use client";

import { useEffect, useRef, type ReactNode } from "react";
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
    const stage = useRef<HTMLDivElement>(null);
    useEffect(() => {
        const scene = stage.current!;
        const fieldCanvas = field.current!;
        const sunCanvas = sun.current!;
        let dispose: (() => void) | undefined;
        const visible = new IntersectionObserver(([entry]) => {
            if (!entry?.isIntersecting) return;
            visible.disconnect();
            dispose = paintField(fieldCanvas, sunCanvas, date);
        });
        visible.observe(fieldCanvas);
        // Extend only below the viewport so the top edge measures the travel.
        const observer = new IntersectionObserver(
            (entries) => {
                const entry = entries.at(-1)!;
                const step = thresholds.filter(
                    (value) => entry.intersectionRatio < value,
                ).length;
                if (step < 2) scene.dataset.scene = step ? "plan" : "forecast";
                else if (step === thresholds.length)
                    scene.dataset.scene = "bill";
                else {
                    if (scene.dataset.scene !== "weather")
                        scene.dataset.scene = "weather";
                    sunCanvas.parentElement!.style.transform = `translateX(${(step - 1.5) * 12.5}%)`;
                }
            },
            { rootMargin: "0px 0px 2200px", threshold: thresholds },
        );
        observer.observe(track.current!);
        return () => {
            observer.disconnect();
            visible.disconnect();
            dispose?.();
        };
    }, [date]);
    return (
        <>
            <div ref={track} className="day-track" aria-hidden="true" />
            <div ref={stage} className="day-stage" data-scene="forecast">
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
