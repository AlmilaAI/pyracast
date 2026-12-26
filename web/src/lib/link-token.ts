import { useSyncExternalStore } from "react";

function subscribe(listener: () => void) {
    window.addEventListener("hashchange", listener);
    return () => window.removeEventListener("hashchange", listener);
}

function token() {
    return (
        new URLSearchParams(window.location.hash.slice(1)).get("token") ?? ""
    );
}

// A fragment stays in the browser when the page is opened or reloaded.
export function useLinkToken() {
    return useSyncExternalStore(subscribe, token, () => "");
}
