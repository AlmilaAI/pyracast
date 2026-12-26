import { cache } from "react";
import { readBundle, tryReadBundle } from "@/lib/content/store";

// One bundle snapshot per server render so metadata, page body and footer never tear across a swap.
export const requestBundle = cache(() => readBundle());
export const tryRequestBundle = cache(() => tryReadBundle());
