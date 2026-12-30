"use client";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent } from "react";
import { apiRead, readAhead, useOwner } from "@/lib/api/query";
import { shiftDay } from "@/lib/format/time";
import {
    FORECAST,
    forecastRequest,
    type ForecastRequest,
} from "./forecast-read";
import { PERFORMANCE, pastDayRequest } from "./past-day-comparison";

// A reader who steps on at once leaves nothing behind for the server to work out.
const PAUSE_MS = 500;

/** Reads the days before and after a past day, one request at a time, so a step to them does not wait. */
export function useNeighbourDays(
    { scope, date, forecastInterval }: ForecastRequest,
    {
        first,
        today,
        enabled,
    }: { first: string; today: string; enabled: boolean },
) {
    const client = useQueryClient();
    const owner = useOwner();
    const readDays = useEffectEvent(async (left: () => boolean) => {
        const reads = [shiftDay(date, -1), shiftDay(date, 1)]
            .filter((day) => day >= first)
            .flatMap((day) => {
                const forecast = forecastRequest({
                    scope,
                    date: day,
                    forecastInterval,
                });
                const compared = pastDayRequest(scope, day, forecastInterval);
                return [
                    apiRead(
                        owner,
                        FORECAST,
                        forecast.options,
                        forecast.cacheKey,
                    ),
                    ...(day < today
                        ? [
                              apiRead(
                                  owner,
                                  PERFORMANCE,
                                  compared.options,
                                  compared.cacheKey,
                              ),
                          ]
                        : []),
                ];
            });
        for (const read of reads) {
            if (left() || !(await readAhead(client, read))) return;
        }
    });
    useEffect(() => {
        if (!enabled) return;
        let gone = false;
        const timer = setTimeout(() => void readDays(() => gone), PAUSE_MS);
        return () => {
            gone = true;
            clearTimeout(timer);
        };
    }, [date, enabled]);
}
