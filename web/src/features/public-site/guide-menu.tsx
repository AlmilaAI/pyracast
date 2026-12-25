"use client";

import type { KeyboardEvent } from "react";

function closeOnEscape(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== "Escape") return;
    const menu = event.currentTarget.closest("details");
    if (!menu) return;
    menu.open = false;
    menu.querySelector("summary")?.focus();
}

export function GuideMenu({
    items,
}: {
    items: { id: string; title: string }[];
}) {
    return (
        <ol>
            {items.map(({ id, title }) => (
                <li key={id}>
                    <a
                        href={`#${id}`}
                        onKeyDown={closeOnEscape}
                        onClick={(event) => {
                            const menu = event.currentTarget.closest("details");
                            if (menu) menu.open = false;
                        }}
                    >
                        {title}
                    </a>
                </li>
            ))}
        </ol>
    );
}

export function GuideDropdown({
    label,
    items,
}: {
    label: string;
    items: { id: string; title: string }[];
}) {
    return (
        <details
            onBlur={(event) => {
                if (!(
                    event.relatedTarget instanceof Node &&
                    event.currentTarget.contains(event.relatedTarget)
                ))
                    event.currentTarget.open = false;
            }}
        >
            <summary onKeyDown={closeOnEscape}>{label}</summary>
            <GuideMenu items={items} />
        </details>
    );
}
