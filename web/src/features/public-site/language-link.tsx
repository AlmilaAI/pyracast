"use client";

import { useEffect, type MouseEvent, type ReactNode } from "react";
import type { Language } from "@/i18n/language";
import type { components } from "@/lib/schema";

type Session = components["schemas"]["SessionOutput"];
type PendingSave = { href: string; follow: boolean; stop: AbortController };

let inflight: PendingSave | null = null;
let mounted = 0;

async function saveForSignedIn(language: Language, stop: AbortSignal) {
    const signal = AbortSignal.any([stop, AbortSignal.timeout(3_000)]);
    const read = await fetch("/api/session/", { cache: "no-store", signal });
    if (!read.ok) return;
    const session = (await read.json()) as Session;
    if (!session.user) return;
    await fetch("/api/session/language/", {
        method: "POST",
        cache: "no-store",
        signal,
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": session.csrf_token,
            ...(session.session_tag
                ? { "X-Session-Tag": session.session_tag }
                : {}),
        },
        body: JSON.stringify({ language }),
    });
}

export function LanguageLink({
    language,
    href,
    className,
    label,
    children,
}: {
    language: Language;
    href: string;
    className?: string;
    label?: string;
    children: ReactNode;
}) {
    useEffect(() => {
        mounted++;
        return () => {
            if (!--mounted) inflight?.stop.abort();
        };
    }, []);

    function choose(follow: boolean) {
        if (inflight) {
            inflight.follow ||= follow;
            if (follow) inflight.href = href;
            return;
        }
        const stop = new AbortController();
        const save: PendingSave = { href, follow, stop };
        inflight = save;
        (
            window as Window & { navigation?: EventTarget }
        ).navigation?.addEventListener(
            "navigate",
            () => {
                save.follow = false;
            },
            { once: true, signal: stop.signal },
        );
        const settle = () => {
            const next = save.follow && !stop.signal.aborted && save.href;
            stop.abort();
            inflight = null;
            if (next) window.location.assign(next);
        };
        void saveForSignedIn(language, stop.signal).then(settle, settle);
    }

    return (
        <a
            className={className}
            href={href}
            aria-label={label}
            hrefLang={language}
            lang={language}
            onAuxClick={(e: MouseEvent<HTMLAnchorElement>) => {
                if (e.button === 1) choose(false);
            }}
            onClick={(e: MouseEvent<HTMLAnchorElement>) => {
                const keep =
                    e.button !== 0 ||
                    e.metaKey ||
                    e.ctrlKey ||
                    e.shiftKey ||
                    e.altKey;
                if (!keep) e.preventDefault();
                choose(!keep);
            }}
        >
            {children}
        </a>
    );
}
