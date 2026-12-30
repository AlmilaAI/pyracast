import { cache } from "react";
import { headers } from "next/headers";
import {
    contentVersionHeader,
    readBundle,
    readBundleVersion,
} from "@/lib/content/store";

// One bundle snapshot per server render so metadata, page body and footer never tear across a swap.
export const requestBundle = cache(() => readBundle());
export const requestPinnedBundle = cache(async () => {
    const version = (await headers()).get(contentVersionHeader);
    return version ? readBundleVersion(version) : readBundle();
});
export function tryRequestBundle() {
    try {
        return requestBundle();
    } catch {
        return null;
    }
}
