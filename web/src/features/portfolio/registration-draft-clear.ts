export type StorageLike = {
    readonly length: number;
    key(index: number): string | null;
    getItem(key: string): string | null;
    setItem(key: string, value: string): void;
    removeItem(key: string): void;
};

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

export function clearAllPlantDrafts(
    storage: StorageLike | null = browserStorage(),
): void {
    if (!storage) return;
    try {
        for (const key of matchingKeys(storage, DRAFT_PREFIX)) {
            storage.removeItem(key);
        }
    } catch {
        // Storage unavailable; degrade cleanly.
    }
}
