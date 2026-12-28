import { useEffect, useRef } from "react";
import type { Loaded } from "@/lib/api/query";
import { focusFragmentTarget } from "@/lib/on-demand";

export function useQuestionFocus(
    prefix: "candidate" | "question",
    {
        loading,
        fetching,
        answered,
        error,
        retry,
    }: Pick<
        Loaded<unknown>,
        "loading" | "fetching" | "answered" | "error" | "retry"
    >,
    present: (id: string) => boolean,
    onMissing: () => void,
) {
    const done = useRef(false);
    useEffect(() => {
        const id = window.location.hash.slice(1);
        if (
            done.current ||
            !id.startsWith(`${prefix}-`) ||
            loading ||
            fetching ||
            error
        )
            return;
        if (!present(id)) {
            // A fresh cache entry can still predate the link.
            if (!answered) {
                retry();
                return;
            }
            done.current = true;
            onMissing();
            return;
        }
        function focus() {
            if (
                document.activeElement !== document.body ||
                focusFragmentTarget(id)
            )
                done.current = true;
            return done.current;
        }
        if (focus()) return;
        // Recorded questions mount in a portal after its card and the lazy section are ready.
        const observer = new MutationObserver(() => {
            if (focus()) observer.disconnect();
        });
        observer.observe(document.body, { childList: true, subtree: true });
        return () => observer.disconnect();
    }, [prefix, loading, fetching, answered, error, retry, present, onMissing]);
}
