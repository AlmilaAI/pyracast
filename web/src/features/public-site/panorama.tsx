"use client";
import { useEffect, useRef } from "react";
import { landscape } from "./landscape";

export function Panorama() {
    const canvas = useRef<HTMLCanvasElement>(null);
    useEffect(() => {
        const element = canvas.current;
        if (!element) return;
        const size = new ResizeObserver(([entry]) => {
            if (!entry) return;
            landscape(element, "dusk", {
                width: entry.contentRect.width,
                height: entry.contentRect.height,
            });
        });
        const view = new IntersectionObserver(
            ([entry]) => {
                if (!entry) return;
                if (entry.isIntersecting) size.observe(element);
                else size.disconnect();
            },
            { rootMargin: "300px 0px" },
        );
        view.observe(element);
        return () => {
            view.disconnect();
            size.disconnect();
        };
    }, []);
    return (
        <canvas className="solar-panorama" ref={canvas} aria-hidden="true" />
    );
}
