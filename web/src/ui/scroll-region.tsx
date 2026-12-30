"use client";

import { useLayoutEffect, useRef, useState, type ReactNode } from "react";

function overflows(element: HTMLElement) {
    return element.clientWidth > 0 && element.scrollWidth > element.clientWidth;
}

export function focusTableCell(id: string) {
    const cell = document.getElementById(id);
    cell?.focus({ preventScroll: true });
    cell?.scrollIntoView({ block: "center", inline: "nearest" });
}

export function ScrollRegion({
    label,
    children,
}: {
    label: string;
    children: ReactNode;
}) {
    const container = useRef<HTMLDivElement>(null);
    // Markup rendered before any script runs keeps an overflowing table reachable by keyboard.
    const [overflowing, setOverflowing] = useState(true);

    useLayoutEffect(() => {
        const element = container.current;
        if (!element) return;
        setOverflowing(overflows(element));
        const observer = new ResizeObserver(() => {
            setOverflowing(overflows(element));
        });
        observer.observe(element);
        const table = element.querySelector(":scope > table");
        if (table) observer.observe(table);
        return () => observer.disconnect();
    }, [children]);

    return (
        <div
            ref={container}
            className="table-scroll"
            role={overflowing ? "region" : undefined}
            aria-label={overflowing ? label : undefined}
            tabIndex={overflowing ? 0 : undefined}
        >
            {children}
        </div>
    );
}
