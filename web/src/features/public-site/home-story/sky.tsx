"use client";

import { useEffect, useRef, type ReactNode } from "react";

// Fraction of sticky travel remaining at each chapter boundary.
const thresholds = [0.8, 0.57, 0.18];

export function Stage({
    title,
    children,
}: {
    title: string;
    children: ReactNode;
}) {
    const story = useRef<HTMLElement>(null);
    const track = useRef<HTMLDivElement>(null);
    const pages = useRef<HTMLDivElement>(null);
    useEffect(() => {
        const section = story.current!;
        if (!window.IntersectionObserver) return;
        const strip = pages.current!;
        const travel = track.current!;
        const observer = new IntersectionObserver(
            (entries) => {
                const remaining = entries.at(-1)!.intersectionRatio;
                const page = thresholds.filter(
                    (value) => remaining < value,
                ).length;
                strip.dataset.page = String(page);
            },
            // Extend below the viewport so only the top edge measures travel.
            { rootMargin: "0px 0px 2200px", threshold: thresholds },
        );
        observer.observe(travel);
        function showBill() {
            if (travel.offsetHeight) section.scrollIntoView({ block: "end" });
            else document.getElementById("hour-cost")?.scrollIntoView();
        }
        function followFragment() {
            if (location.hash === "#hour-cost") showBill();
        }
        let onBill = false;
        const reader = new IntersectionObserver(
            (entries) => {
                onBill = entries.at(-1)!.intersectionRatio >= 0.5;
            },
            { threshold: 0.5 },
        );
        reader.observe(document.getElementById("hour-cost")!);
        // The first window already shows the story's top, so wait for a scroll towards it.
        const near = new IntersectionObserver(
            (entries) => {
                if (!entries.at(-1)!.isIntersecting) return;
                section.dataset.near = "";
                near.disconnect();
            },
            { rootMargin: `0px 0px ${-window.innerHeight / 4}px` },
        );
        near.observe(section);
        section.dataset.ready = "";
        let sticky = travel.offsetHeight > 0;
        // Only a switch between stacked and sticky loses the reader's place.
        // Resize events run before observers report the new layout.
        function keepBill() {
            const was = sticky;
            sticky = travel.offsetHeight > 0;
            if (sticky !== was && onBill) showBill();
        }
        window.addEventListener("hashchange", followFragment);
        window.addEventListener("resize", keepBill);
        followFragment();
        return () => {
            window.removeEventListener("hashchange", followFragment);
            window.removeEventListener("resize", keepBill);
            reader.disconnect();
            near.disconnect();
            observer.disconnect();
            delete section.dataset.ready;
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
                <div ref={pages} className="day-pages">
                    {children}
                </div>
            </div>
        </section>
    );
}
