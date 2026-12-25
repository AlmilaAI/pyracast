// Tracks ongoing forecast renewals across tab switches and day navigation so
// the hang escape hatch does not reset while the engineer moves around.
export const UPDATE_WAIT_UNLOCK_MS = 60_000;

const PENDING_MAX_AGE_MS = 10 * 60_000;

type WaitEntry = {
    episode: string;
    sinceMs: number;
    overdue: boolean;
    unlocked: boolean;
};

type PendingUpdate = {
    firstDate: string;
    lastDate: string;
    sinceMs: number;
};

const entries = new Map<string, WaitEntry>();
const clearedAt = new Map<string, number>();
const pendingByPlant = new Map<number, PendingUpdate>();
const listeners = new Set<() => void>();
let revision = 0;

const waitKey = (plantId: number, date: string) => `${plantId}|${date}`;

function notify() {
    revision += 1;
    for (const listener of listeners) listener();
}

export function subscribeUpdateWait(listener: () => void) {
    listeners.add(listener);
    return () => {
        listeners.delete(listener);
    };
}

export function getUpdateWaitRevision() {
    return revision;
}

export function markForecastUpdating(
    plantId: number,
    firstDate: string,
    lastDate: string,
    now = Date.now(),
) {
    pendingByPlant.set(plantId, { firstDate, lastDate, sinceMs: now });
}

export function readUpdateWait(
    plantId: number,
    date: string,
    episode: string,
): { overdue: boolean; unlocked: boolean } {
    const existing = entries.get(waitKey(plantId, date));
    if (!existing || existing.episode !== episode)
        return { overdue: false, unlocked: false };
    return { overdue: existing.overdue, unlocked: existing.unlocked };
}

export function syncUpdateWait(
    plantId: number,
    date: string,
    episode: string,
    now = Date.now(),
): number | null {
    const key = waitKey(plantId, date);
    let entry = entries.get(key);
    let changed = false;
    if (!entry || entry.episode !== episode) {
        const pending = pendingByPlant.get(plantId);
        const lastCleared = clearedAt.get(key) ?? Number.NEGATIVE_INFINITY;
        const sinceMs =
            pending &&
            pending.sinceMs > lastCleared &&
            now - pending.sinceMs <= PENDING_MAX_AGE_MS &&
            date >= pending.firstDate &&
            date <= pending.lastDate
                ? pending.sinceMs
                : now;
        entry = {
            episode,
            sinceMs,
            overdue: now - sinceMs >= UPDATE_WAIT_UNLOCK_MS,
            unlocked: false,
        };
        entries.set(key, entry);
        changed = true;
    } else if (!entry.overdue && now - entry.sinceMs >= UPDATE_WAIT_UNLOCK_MS) {
        entry = { ...entry, overdue: true };
        entries.set(key, entry);
        changed = true;
    }
    if (changed) notify();
    if (entry.overdue || entry.unlocked) return null;
    return Math.max(0, entry.sinceMs + UPDATE_WAIT_UNLOCK_MS - now);
}

export function markUpdateWaitOverdue(
    plantId: number,
    date: string,
    episode: string,
) {
    const key = waitKey(plantId, date);
    const existing = entries.get(key);
    if (!existing || existing.episode !== episode || existing.overdue) return;
    entries.set(key, { ...existing, overdue: true });
    notify();
}

export function unlockUpdateWait(
    plantId: number,
    date: string,
    episode: string,
    now = Date.now(),
) {
    const key = waitKey(plantId, date);
    const existing = entries.get(key);
    const sinceMs =
        existing && existing.episode === episode ? existing.sinceMs : now;
    entries.set(key, { episode, sinceMs, overdue: true, unlocked: true });
    notify();
}

export function clearUpdateWait(
    plantId: number,
    date: string,
    now = Date.now(),
) {
    const key = waitKey(plantId, date);
    if (entries.delete(key)) {
        clearedAt.set(key, now);
        notify();
    }
}
