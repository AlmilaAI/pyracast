export type StorageLike = {
    readonly length: number;
    key(index: number): string | null;
    getItem(key: string): string | null;
    setItem(key: string, value: string): void;
    removeItem(key: string): void;
};

export const DRAFT_VERSION = 2;
export const DRAFT_PREFIX = "pyracast.plantDraft.v1.";

export function browserStorage(): StorageLike | null {
    if (typeof window === "undefined") return null;
    try {
        return window.localStorage;
    } catch {
        return null;
    }
}

function matchingKeys(storage: StorageLike, prefix: string): readonly string[] {
    const keys: string[] = [];
    for (let index = 0; index < storage.length; index += 1) {
        const name = storage.key(index);
        if (name && name.startsWith(prefix)) keys.push(name);
    }
    return keys;
}

export function clearUserPlantDrafts(
    userId: number,
    storage: StorageLike | null = browserStorage(),
): void {
    if (!storage) return;
    try {
        for (const key of matchingKeys(storage, `${DRAFT_PREFIX}${userId}.`)) {
            storage.removeItem(key);
        }
    } catch {
        // Storage unavailable; degrade cleanly.
    }
}

type DraftSession = {
    userId: number;
    sessionTag: string;
};

export function clearAllPlantDrafts(
    storage: StorageLike | null = browserStorage(),
): void {
    clearOtherPlantDrafts(null, storage);
}

function belongsToSession(raw: string | null, sessionTag: string): boolean {
    if (raw === null) return false;
    try {
        const parsed: unknown = JSON.parse(raw);
        return (
            typeof parsed === "object" &&
            parsed !== null &&
            !Array.isArray(parsed) &&
            (parsed as Record<string, unknown>).version === DRAFT_VERSION &&
            (parsed as Record<string, unknown>).sessionTag === sessionTag
        );
    } catch {
        return false;
    }
}

export function clearOtherPlantDrafts(
    present: DraftSession | null = null,
    storage: StorageLike | null = browserStorage(),
): void {
    if (!storage) return;
    const ownPrefix = present?.sessionTag
        ? `${DRAFT_PREFIX}${present.userId}.`
        : null;
    try {
        for (const key of matchingKeys(storage, DRAFT_PREFIX)) {
            if (
                !ownPrefix ||
                !key.startsWith(ownPrefix) ||
                !belongsToSession(storage.getItem(key), present!.sessionTag)
            ) {
                storage.removeItem(key);
            }
        }
    } catch {
        return;
    }
}
