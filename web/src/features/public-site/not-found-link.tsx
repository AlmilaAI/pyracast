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
    secondary?: readonly Target[];
}) {
    const inApp = usePathname().startsWith(app.href);
    const target = inApp ? app : home;
    return (
        <>
            <a href={target.href}>{target.label}</a>
            {!inApp &&
                secondary?.map(({ href, label }) => (
                    <a key={href} href={href}>
                        {label}
                    </a>
                ))}
        </>
    );
}
