"use client";

import { useEffect, useRef, type ReactNode } from "react";

// Fraction of the sticky travel remaining when the next chapter starts.
const thresholds = [0.8, 0.57, 0.18];
const chapters = ["forecast", "plan", "weather", "bill"];

export function Stage({
    title,
    children,
}: {
    title: string;
    children: ReactNode;
}) {
    const story = useRef<HTMLElement>(null);
    const track = useRef<HTMLDivElement>(null);
    useEffect(() => {
        const section = story.current!;
        if (!window.IntersectionObserver) return;
        const observer = new IntersectionObserver(
            (entries) => {
                const remaining = entries.at(-1)!.intersectionRatio;
                const step = thresholds.filter(
                    (value) => remaining < value,
                ).length;
                section.dataset.scene = chapters[step];
            },
            // Extend below the viewport so only the top edge measures travel.
            { rootMargin: "0px 0px 2200px", threshold: thresholds },
        );
        observer.observe(track.current!);
        section.dataset.scene = "forecast";
        section.dataset.ready = "";
        function followFragment() {
            if (location.hash === "#hour-cost" && track.current?.offsetHeight)
                section.scrollIntoView({ block: "end" });
        }
        followFragment();
        window.addEventListener("hashchange", followFragment);
        return () => {
            window.removeEventListener("hashchange", followFragment);
            observer.disconnect();
            delete section.dataset.ready;
            delete section.dataset.scene;
        };
    }, []);
    return (
        <section
            ref={story}
            id="home-story"
            className="day-story"
            aria-label={title}
            data-nosnippet=""
        >
            <div ref={track} className="day-track" aria-hidden="true" />
            <div className="day-stage">
                <div className="day-ground" aria-hidden="true" />
                {children}
            </div>
        </section>
    );
}
