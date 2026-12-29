import type { Loaded } from "@/lib/api/query";
import type { components } from "@/lib/schema";
import { resourceState } from "@/ui/resource-state";

export type MarketClockData = components["schemas"]["MarketClockOutput"];
export type MarketClockHour = components["schemas"]["MarketClockHourOutput"];
export type MarketClockGates = components["schemas"]["MarketClockGatesOutput"];
export type MarketClockCause = components["schemas"]["CauseEnum"];
type MarketClockUnavailableReason =
    components["schemas"]["MarketClockOutputUnavailableReasonEnum"];

// Default expanded threshold for MWh-scale plants when larger moves exist (GÖP lot size: 0.1 MWh).
const DEFAULT_EXPANDED_MWH = 0.1;

export type MarketClockState =
    | { status: "loading" }
    | { status: "error"; message: string; retry: () => void }
    | {
          status: "unavailable";
          reason: MarketClockUnavailableReason;
          forecastsOffSince: string | null;
      }
    | { status: "empty"; data: MarketClockData }
    | {
          status: "ready";
          data: MarketClockData;
          visibleHours: readonly MarketClockHour[];
          hiddenCount: number;
          hiddenHasSmallChanges: boolean;
          changedCount: number;
          missingDeltaCount: number;
          totalDeltaMwh: number | null;
          totalPartial: boolean;
          topMoverStarts: ReadonlySet<string>;
          hasMissingMorning: boolean;
      };

export function normalizeCause(
    cause: MarketClockData["cause"],
): MarketClockCause | null {
    return cause ? cause : null;
}

function normalizeUnavailableReason(
    reason: MarketClockData["unavailable_reason"],
): MarketClockUnavailableReason | null {
    return reason ? reason : null;
}

function isNonZeroDelta(hour: MarketClockHour): boolean {
    return (
        typeof hour.delta_mwh === "number" &&
        Number.isFinite(hour.delta_mwh) &&
        hour.delta_mwh !== 0
    );
}

function computeTotalDelta(hours: readonly MarketClockHour[]): {
    total: number | null;
    partial: boolean;
    missingCount: number;
} {
    let total = 0;
    let comparableCount = 0;
    let missingCount = 0;
    for (const hour of hours) {
        if (
            typeof hour.delta_mwh === "number" &&
            Number.isFinite(hour.delta_mwh)
        ) {
            total += hour.delta_mwh;
            comparableCount += 1;
        } else {
            missingCount += 1;
        }
    }
    return {
        total: comparableCount > 0 ? total : null,
        partial: comparableCount > 0 && missingCount > 0,
        missingCount,
    };
}

function selectTopMovers(
    hours: readonly MarketClockHour[],
): ReadonlySet<string> {
    const ranked = hours
        .filter((hour): hour is MarketClockHour & { delta_mwh: number } =>
            isNonZeroDelta(hour),
        )
        .sort(
            (left, right) =>
                Math.abs(right.delta_mwh) - Math.abs(left.delta_mwh),
        );
    return new Set(ranked.slice(0, 3).map((hour) => hour.start));
}

function selectDefaultVisible(
    hours: readonly MarketClockHour[],
    scale: number,
): {
    visibleHours: MarketClockHour[];
    hiddenCount: number;
    hiddenHasSmallChanges: boolean;
} {
    const hasLotSizedMove =
        scale === 1 &&
        hours.some(
            (hour) =>
                typeof hour.delta_mwh === "number" &&
                Number.isFinite(hour.delta_mwh) &&
                Math.abs(hour.delta_mwh) >= DEFAULT_EXPANDED_MWH,
        );
    const visibleHours: MarketClockHour[] = [];
    let hiddenCount = 0;
    let hiddenHasSmallChanges = false;
    for (const hour of hours) {
        const missingWithLatest =
            hour.delta_mwh === null && hour.latest_mwh !== null;
        const expanded = missingWithLatest
            ? true
            : hasLotSizedMove
              ? typeof hour.delta_mwh === "number" &&
                Math.abs(hour.delta_mwh) >= DEFAULT_EXPANDED_MWH
              : isNonZeroDelta(hour);
        if (expanded) {
            visibleHours.push(hour);
        } else {
            hiddenCount += 1;
            if (isNonZeroDelta(hour)) hiddenHasSmallChanges = true;
        }
    }
    return { visibleHours, hiddenCount, hiddenHasSmallChanges };
}

export function isGateOpenAt(
    serverOpen: boolean,
    closesAt: string,
    nowMs: number,
): boolean {
    if (!serverOpen) return false;
    const closeMs = Date.parse(closesAt);
    return Number.isFinite(closeMs) ? nowMs < closeMs : true;
}

export function nextGateTransitionMs(
    data: MarketClockData,
    nowMs: number,
): number | null {
    const candidates: number[] = [];
    const consider = (open: boolean, closesAt: string) => {
        if (!open) return;
        const ms = Date.parse(closesAt);
        if (Number.isFinite(ms) && ms > nowMs) candidates.push(ms);
    };
    if (data.gates) {
        consider(data.gates.gop.open, data.gates.gop.closes_at);
        consider(data.gates.kgup.open, data.gates.kgup.closes_at);
        consider(
            data.gates.last_plan_update.open,
            data.gates.last_plan_update.closes_at,
        );
    }
    for (const hour of data.hours) {
        consider(hour.plan_update_open, hour.plan_update_closes_at);
    }
    return candidates.length > 0 ? Math.min(...candidates) : null;
}

export function resolveMarketClock(
    resource: Loaded<MarketClockData>,
): MarketClockState {
    const state = resourceState(resource);
    if (state.status === "loading") return { status: "loading" };
    if (state.status === "failed") {
        return {
            status: "error",
            message: resource.error ?? "",
            retry: resource.retry,
        };
    }

    const data = state.data;
    const unavailable = normalizeUnavailableReason(data.unavailable_reason);
    if (unavailable) {
        return {
            status: "unavailable",
            reason: unavailable,
            forecastsOffSince: data.forecasts_off_since ?? null,
        };
    }

    if (!Array.isArray(data.hours) || !data.display_units) {
        return {
            status: "unavailable",
            reason: "forecast_unavailable",
            forecastsOffSince: null,
        };
    }

    const hasValues = data.hours.some(
        (hour) => hour.morning_mwh !== null || hour.latest_mwh !== null,
    );
    if (data.hours.length === 0 || !hasValues) {
        return { status: "empty", data };
    }

    const changedCount = data.hours.filter(isNonZeroDelta).length;
    const { visibleHours, hiddenCount, hiddenHasSmallChanges } =
        selectDefaultVisible(data.hours, data.display_units.scale);
    const { total, partial, missingCount } = computeTotalDelta(data.hours);

    return {
        status: "ready",
        data,
        visibleHours,
        hiddenCount,
        hiddenHasSmallChanges,
        changedCount,
        missingDeltaCount: missingCount,
        totalDeltaMwh: total,
        totalPartial: partial,
        topMoverStarts: selectTopMovers(visibleHours),
        hasMissingMorning:
            data.morning === null ||
            normalizeCause(data.cause) === "missing_morning",
    };
}
