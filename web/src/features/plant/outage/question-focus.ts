import { useEffect, useRef } from "react";
import type { Loaded } from "@/lib/api/query";
import { focusFragmentTarget } from "@/lib/on-demand";

export function useQuestionFocus(
    prefix: "candidate" | "question",
    {
        loading,
        answered,
        error,
        retry,
    }: Pick<Loaded<unknown>, "loading" | "answered" | "error" | "retry">,
    present: (id: string) => boolean,
    onMissing: () => void,
) {
    const done = useRef(false);
    useEffect(() => {
        const id = window.location.hash.slice(1);
        if (done.current || !id.startsWith(`${prefix}-`) || loading || error)
            return;
        if (!present(id)) {
            // A cached list may predate the link. Join any read already in flight.
            if (!answered) {
                retry();
                return;
            }
            done.current = true;
            onMissing();
            return;
        }
        if (focusFragmentTarget(id)) {
            done.current = true;
            return;
        }
        // Recorded questions mount in a portal after its card and the lazy section are ready.
        const observer = new MutationObserver(() => {
            if (focusFragmentTarget(id)) {
                done.current = true;
                observer.disconnect();
            }
        });
        observer.observe(document.body, { childList: true, subtree: true });
        return () => observer.disconnect();
    }, [prefix, loading, answered, error, retry, present, onMissing]);
}
