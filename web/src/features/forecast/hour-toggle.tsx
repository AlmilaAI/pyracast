import type { ReactNode } from "react";

export function HourToggle({
    open,
    rowIds,
    onToggle,
    children,
}: {
    open: boolean;
    rowIds: string[];
    onToggle: () => void;
    children: ReactNode;
}) {
    return (
        <button
            type="button"
            className="forecast-hour-toggle"
            aria-expanded={open}
            aria-controls={open ? rowIds.join(" ") : undefined}
            onClick={onToggle}
        >
            <span className="forecast-hour-chevron" aria-hidden="true">
                {open ? "▾" : "▸"}
            </span>
            <span>{children}</span>
        </button>
    );
}
