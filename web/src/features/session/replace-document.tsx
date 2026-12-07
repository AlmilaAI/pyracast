"use client";

import { useEffect, useRef } from "react";
import { LaunchCard } from "./app-root";

export function ReplaceDocument({ href }: { href: string }) {
    const dispatchedDocument = useRef<string | null>(null);
    useEffect(() => {
        if (dispatchedDocument.current === href) return;
        dispatchedDocument.current = href;
        window.location.replace(href);
    }, [href]);
    return <LaunchCard />;
}
