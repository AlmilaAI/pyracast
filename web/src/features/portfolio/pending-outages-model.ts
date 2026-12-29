import {
    formatClock,
    formatShortDate,
    fromPlantDay,
    plantDay,
} from "@/lib/format/time";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";

export const MARKET_TIMEZONE = "Europe/Istanbul";
export const COMPACT_PENDING_LIMIT = 3;

export type PendingOutageItem =
    components["schemas"]["OutageAcknowledgementItemOutput"];

type PendingDayGroup = "today" | "tomorrow" | "later";

export type ClassifiedPendingOutage = {
    item: PendingOutageItem;
    dayGroup: PendingDayGroup;
    startDay: string;
};

export function mergePendingPages(
    base: readonly PendingOutageItem[],
    extra: readonly PendingOutageItem[],
): PendingOutageItem[] {
    const byId = new Map<number, PendingOutageItem>();
    for (const row of base) {
        byId.set(row.incident_id, row);
    }
    for (const row of extra) {
        if (!byId.has(row.incident_id)) {
            byId.set(row.incident_id, row);
        }
    }
    return [...byId.values()];
}

export function classifyPendingOutages(
    items: readonly PendingOutageItem[],
    now: Date,
): ClassifiedPendingOutage[] {
    const today = plantDay(MARKET_TIMEZONE, 0, now);
    const tomorrow = plantDay(MARKET_TIMEZONE, 1, now);
    const unique = mergePendingPages(items, []);
    unique.sort((left, right) => {
        const startDiff =
            Date.parse(left.starts_at) - Date.parse(right.starts_at);
        if (Number.isFinite(startDiff) && startDiff !== 0) {
            return startDiff;
        }
        return left.incident_id - right.incident_id;
    });
    return unique.map((item) => {
        const startDay = plantDay(MARKET_TIMEZONE, 0, new Date(item.starts_at));
        const dayGroup: PendingDayGroup =
            startDay <= today
                ? "today"
                : startDay === tomorrow
                  ? "tomorrow"
                  : "later";
        return { item, dayGroup, startDay };
    });
}

export function pendingOutageHref(
    tenantId: number,
    row: Pick<PendingOutageItem, "region_id" | "incident_id">,
): string {
    return `${routes.plant(tenantId, row.region_id, "outages")}#outage-${row.incident_id}`;
}

export function nextPageNumber(nextUrl: string | null): number | null {
    if (!nextUrl) return null;
    try {
        const parsed = new URL(nextUrl, "http://localhost");
        const raw = parsed.searchParams.get("page");
        if (!raw) return null;
        const page = Number(raw);
        return Number.isInteger(page) && page >= 2 ? page : null;
    } catch {
        return null;
    }
}

export function msUntilNextMarketMidnight(now: Date): number {
    const tomorrow = plantDay(MARKET_TIMEZONE, 1, now);
    const nextMidnight = fromPlantDay(tomorrow, MARKET_TIMEZONE);
    if (!nextMidnight) return 60_000;
    const diff = Date.parse(nextMidnight) - now.getTime();
    // Clamp to a positive bounded timer so clock jumps remain safe.
    return Math.min(Math.max(100, diff + 50), 24 * 60 * 60 * 1000);
}

export function formatPendingPeriod(
    row: Pick<PendingOutageItem, "starts_at" | "ends_at">,
    locale: string,
    today: string,
    ongoingLabel: (time: string) => string,
): string {
    const startDay = plantDay(MARKET_TIMEZONE, 0, new Date(row.starts_at));
    const startClock = formatClock(row.starts_at, MARKET_TIMEZONE);
    if (row.ends_at) {
        const endDay = plantDay(MARKET_TIMEZONE, 0, new Date(row.ends_at));
        const endClock = formatClock(row.ends_at, MARKET_TIMEZONE);
        if (startDay === endDay) {
            return `${startClock}–${endClock}`;
        }
        const startDate = formatShortDate(
            locale,
            row.starts_at,
            MARKET_TIMEZONE,
            today,
        );
        const endDate = formatShortDate(
            locale,
            row.ends_at,
            MARKET_TIMEZONE,
            today,
        );
        return `${startDate} ${startClock}–${endDate} ${endClock}`;
    }
    if (startDay === today) {
        return ongoingLabel(startClock);
    }
    const startDate = formatShortDate(
        locale,
        row.starts_at,
        MARKET_TIMEZONE,
        today,
    );
    return ongoingLabel(`${startDate} ${startClock}`);
}
