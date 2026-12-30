import { cache } from "react";
import { headers } from "next/headers";
import {
    contentVersionHeader,
    readBundle,
    readBundleVersion,
} from "@/lib/content/store";

// One bundle snapshot per server render, pinned to the release version proxy.ts resolved,
// so metadata, page body, navigation and footer never tear across a swap.
export const requestBundle = cache(async () => {
    const version = (await headers()).get(contentVersionHeader);
    return version ? readBundleVersion(version) : readBundle();
});
export async function tryRequestBundle() {
    try {
        return await requestBundle();
    } catch {
        return null;
    }
}
