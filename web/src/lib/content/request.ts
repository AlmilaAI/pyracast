import { cache } from "react";
import { readBundle } from "@/lib/content/store";

// One bundle snapshot per server render so metadata, page body and footer never tear across a swap.
export const requestBundle = cache(() => readBundle());
export function tryRequestBundle() {
    try {
        return requestBundle();
    } catch {
        return null;
    }
}
