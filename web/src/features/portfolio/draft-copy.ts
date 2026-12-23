"use client";
import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import {
    canKeepDraft,
    clearDraft,
    holdsDraft,
    writeDraft,
    type DraftPolicy,
    type DraftScope,
    type RegistrationDraft,
} from "./registration-draft";

const listeners = new Set<() => void>();

function notify() {
    for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
    listeners.add(listener);
    window.addEventListener("storage", listener);
    return () => {
        listeners.delete(listener);
        window.removeEventListener("storage", listener);
    };
}

/** Keeps the browser copy of the draft in this tab. All tabs of a workspace share the one copy. */
export function useDraftCopy(
    draft: RegistrationDraft,
    {
        restored,
        active,
        scope,
        sessionTag,
        policy,
    }: {
        restored: RegistrationDraft | null;
        active: boolean;
        scope: DraftScope | null;
        sessionTag: string;
        policy: DraftPolicy;
    },
) {
    const copied = useRef(restored);
    const payload = useMemo(
        () => ({ ...draft, sessionTag }),
        [draft, sessionTag],
    );
    const held = useSyncExternalStore(
        subscribe,
        () => scope !== null && holdsDraft(scope, payload),
        () => false,
    );
    useEffect(() => {
        if (!active || !scope || !sessionTag) return;
        if (canKeepDraft(policy) && copied.current === draft) return;
        if (writeDraft(scope, payload, { policy })) copied.current = draft;
        notify();
    }, [active, scope, sessionTag, policy, draft, payload]);

    function clear() {
        const own = copied.current;
        copied.current = null;
        if (!scope || !own || !holdsDraft(scope, { ...own, sessionTag }))
            return;
        clearDraft(scope);
        notify();
    }

    return { held, clear };
}
