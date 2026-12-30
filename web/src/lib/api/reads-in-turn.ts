"use client";
import { hashKey, useQueries, useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import { useOffline } from "../connection";
import type { Answer, PathFor, RequestOptions } from "./client";
import { ApiError } from "./errors";
import { apiRead, shownAnswer, useOwner, type Loaded } from "./query";

const KEPT_MS = 5 * 60_000;
// With the quickest beat, 30 seconds while plants are waited for, this leaves a third of the 60
// reads a minute to the person's other pages.
const MOST_IN_A_BEAT = 20;

export type TurnRead<T> = Pick<
    Loaded<T>,
    "data" | "error" | "denied" | "retryAfter" | "updatedAt"
> & {
    outdated: boolean;
    fetching: boolean;
    retrying: boolean;
    retry?: () => void;
    retryHeld?: boolean;
};

type Request<P extends PathFor<"get">> = {
    options: RequestOptions<P, "get">;
    cacheKey: readonly unknown[];
};

const refusedByLimit = (error: unknown) =>
    error instanceof ApiError && error.status === 429;

/**
 * Reads one request after another, so a page about many plants keeps at most one of the server's few
 * threads. `beat` is the time of the page's own last refresh: with each beat a failed or unsettled
 * answer and one older than five minutes are read once more. The rate limit counts per person, so
 * twenty reads, or one that it refused, hold the others back until the next beat.
 */
export function useReadsInTurn<P extends PathFor<"get">>(
    path: P,
    requests: readonly Request<P>[],
    beat: number,
    unsettled: (answer: Answer<P, "get">) => boolean,
): TurnRead<Answer<P, "get">>[] {
    const owner = useOwner();
    const offline = useOffline();
    const inFlight = useRef(false);
    const [manual, setManual] = useState<{
        beat: number;
        count: number;
        key: string | null;
    }>({ beat, count: 0, key: null });
    const extra = manual.beat === beat ? manual.count : 0;
    const client = useQueryClient();
    const queries = requests.map(({ options, cacheKey }) => ({
        ...apiRead(owner, path, options, cacheKey),
        enabled: false,
    }));
    const results = useQueries({ queries });
    const reads = results.map((result, index) => ({
        ...shownAnswer<Answer<P, "get">>(result),
        updatedAt: result.dataUpdatedAt,
        fetching: result.fetchStatus === "fetching",
        retrying:
            manual.key !== null &&
            manual.key === hashKey(queries[index]!.queryKey),
        outdated: !!client.getQueryState(queries[index]!.queryKey)
            ?.isInvalidated,
    }));
    const answeredAt = results.map(({ dataUpdatedAt, errorUpdatedAt }) =>
        Math.max(dataUpdatedAt, errorUpdatedAt),
    );
    const isDue = (index: number) => {
        const at = answeredAt[index]!;
        if (at >= beat) return false;
        const { data, error, outdated } = reads[index]!;
        return (
            data === undefined ||
            error !== undefined ||
            unsettled(data) ||
            at < beat - KEPT_MS ||
            outdated
        );
    };
    const held =
        manual.key !== null ||
        results.some(({ fetchStatus }) => fetchStatus !== "idle") ||
        answeredAt.filter((at) => at >= beat).length + extra >=
            MOST_IN_A_BEAT ||
        results.some(
            ({ error, errorUpdatedAt }) =>
                errorUpdatedAt >= beat && refusedByLimit(error),
        );
    // The longest unread first, or the head of a long list would keep the rest waiting for ever.
    let turn = -1;
    if (!held)
        for (let i = 0; i < results.length; i++) {
            if (isDue(i) && (turn < 0 || answeredAt[i]! < answeredAt[turn]!))
                turn = i;
        }
    const next = results[turn];
    const key = next && hashKey(queries[turn]!.queryKey);
    const read = useEffectEvent(() => {
        if (next) void next.refetch({ cancelRefetch: false });
    });
    useEffect(() => {
        if (key) read();
    }, [key, beat]);
    return reads.map((answer, index) => {
        if (!answer.error || answer.denied) return answer;
        const retryHeld = held || offline || turn >= 0;
        return {
            ...answer,
            retryHeld,
            retry: () => {
                if (retryHeld || inFlight.current || !navigator.onLine) return;
                inFlight.current = true;
                // Re-reading the same key does not increase the number of distinct answers.
                setManual({
                    beat,
                    count: extra + 1,
                    key: hashKey(queries[index]!.queryKey),
                });
                void results[index]!.refetch({ cancelRefetch: false }).finally(
                    () => {
                        inFlight.current = false;
                        setManual((current) => ({
                            ...current,
                            key: null,
                        }));
                    },
                );
            },
        };
    });
}
