import { useEffect, useId, useRef } from "react";
import type { Row } from "./reminder-draft";

export function useReminderRows(
    rows: Row[],
    update: (change: (rows: Row[]) => Row[]) => void,
) {
    const prefix = useId();
    const pending = useRef<number | null>(null);
    useEffect(() => {
        if (pending.current !== null) {
            document.getElementById(`${prefix}-${pending.current}`)?.focus();
            pending.current = null;
        }
    }, [prefix, rows]);
    return {
        prefix,
        setText: (id: number, text: string) =>
            update((current) =>
                current.map((row) => (row.id === id ? { ...row, text } : row)),
            ),
        append: () => {
            const id = Math.max(-1, ...rows.map((row) => row.id)) + 1;
            pending.current = id;
            update((current) => [...current, { id, text: "" }]);
        },
        remove: (row: Row, index: number) => {
            const neighbour = rows[index + 1] ?? rows[index - 1];
            if (neighbour) pending.current = neighbour.id;
            update((current) => current.filter(({ id }) => id !== row.id));
        },
    };
}

export function RemoveReminderRow({
    label,
    onRemove,
}: {
    label: string;
    onRemove: () => void;
}) {
    return (
        <button
            type="button"
            className="button secondary"
            aria-label={label}
            onClick={onRemove}
        >
            <span aria-hidden="true">&times;</span>
        </button>
    );
}
