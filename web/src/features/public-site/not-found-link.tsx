"use client";

import { usePathname } from "next/navigation";

type Target = { href: string; label: string };

export function NotFoundLink({
    home,
    app,
    secondary,
}: {
    home: Target;
    app: Target;
    secondary?: Target;
}) {
    const inApp = usePathname().startsWith(app.href);
    const target = inApp ? app : home;
    return (
        <>
            <a href={target.href}>{target.label}</a>
            {!inApp && secondary && (
                <a href={secondary.href}>{secondary.label}</a>
            )}
        </>
    );
}
