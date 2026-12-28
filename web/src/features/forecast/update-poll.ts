"use client";
import { useRef } from "react";
import type { Forecast } from "@/lib/api";
import { cadence, type PollCadence, type PollState } from "@/lib/api/query";

// Stepped wait cadence on a visible page: 0-30 s every 2 s (15 req), 30-120 s every 10 s (9 req),
// 120-600 s every 30 s (16 req), then stop; hidden tabs make zero requests via Query defaults.
const FAST_UPDATING_POLL_MS = 2_000;
const MEDIUM_UPDATING_POLL_MS = 10_000;
const FAST_WAIT_UNTIL_MS = 30_000;
const MEDIUM_WAIT_UNTIL_MS = 120_000;
const MAX_WAIT_MS = 600_000;

type WaitTracker = {
    viewKey: string;
    startedAt: number | null;
    wasLate: boolean;
    episode: string;
};

function isPendingForecastUpdate(
    data: Pick<Forecast, "forecast_update" | "refresh_state"> | undefined,
): boolean {
    return (
        data?.forecast_update?.state === "updating" ||
        data?.refresh_state === "calculating"
    );
}

function updatingPollInterval(
    elapsedMs: number,
    failed: boolean,
): number | false {
    if (elapsedMs >= MAX_WAIT_MS) return false;
    if (failed) return MEDIUM_UPDATING_POLL_MS;
    if (elapsedMs < FAST_WAIT_UNTIL_MS) return FAST_UPDATING_POLL_MS;
    if (elapsedMs < MEDIUM_WAIT_UNTIL_MS) return MEDIUM_UPDATING_POLL_MS;
    return cadence.live;
}

function updateEpisode(data: Forecast | undefined): string {
    return `${data?.issue?.slot_at ?? ""}|${data?.forecast_update?.updated_at ?? ""}`;
}

export function useForecastUpdatePoll(
    viewKey: string,
    followsArrivals: boolean,
): { poll: PollCadence<Forecast>; resetWait: () => void } {
    const tracker = useRef<WaitTracker>({
        viewKey,
        startedAt: null,
        wasLate: false,
        episode: "",
    });
    const resetWait = () => {
        tracker.current = {
            viewKey,
            startedAt: null,
            wasLate: false,
            episode: "",
        };
    };
    const poll: PollCadence<Forecast> = followsArrivals
        ? (data: Forecast | undefined, { failed }: PollState) => {
              const episode = updateEpisode(data);
              if (!isPendingForecastUpdate(data)) {
                  tracker.current = {
                      viewKey,
                      startedAt: null,
                      wasLate: false,
                      episode,
                  };
                  return cadence.background;
              }
              const now = Date.now();
              const late = Boolean(data?.forecast_update?.late);
              const prev = tracker.current;
              const restart =
                  prev.startedAt === null ||
                  prev.viewKey !== viewKey ||
                  prev.episode !== episode ||
                  (prev.wasLate && !late);
              const startedAt =
                  restart || prev.startedAt === null ? now : prev.startedAt;
              tracker.current = { viewKey, startedAt, wasLate: late, episode };
              return updatingPollInterval(Math.max(0, now - startedAt), failed);
          }
        : false;
    return { poll, resetWait };
}
