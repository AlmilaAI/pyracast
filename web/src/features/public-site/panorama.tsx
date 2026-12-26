"use client";
import { useEffect, useRef } from "react";
import { landscape } from "./landscape";

export function Panorama() {
    const canvas = useRef<HTMLCanvasElement>(null);
    useEffect(() => {
        const element = canvas.current!;
        const size = new ResizeObserver(() => landscape(element, "dusk"));
        const view = new IntersectionObserver(([entry]) => {
            if (entry!.isIntersecting) size.observe(element);
            else size.disconnect();
        });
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
