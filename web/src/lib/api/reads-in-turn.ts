"use client";
import { hashKey, useQueries, useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent } from "react";
import type { Answer, PathFor, RequestOptions } from "./client";
import { ApiError } from "./errors";
import { apiRead, shownAnswer, useOwner, type Loaded } from "./query";

const KEPT_MS = 5 * 60_000;

export type TurnRead<T> = Pick<
    Loaded<T>,
    "data" | "error" | "denied" | "retryAfter" | "updatedAt"
>;

type Request<P extends PathFor<"get">> = {
    options: RequestOptions<P, "get">;
    cacheKey: readonly unknown[];
};

const refusedByLimit = (error: unknown) =>
    error instanceof ApiError && error.status === 429;

/**
 * Reads one request after another, so a page about many plants keeps at most one of the server's few
 * threads. `beat` is the time of the page's own last refresh: with each beat a failed or unsettled
 * answer and one older than five minutes are read once more. A read refused by the rate limit holds
 * the others back until the next beat.
 */
export function useReadsInTurn<P extends PathFor<"get">>(
    path: P,
    requests: readonly Request<P>[],
    beat: number,
    unsettled: (answer: Answer<P, "get">) => boolean,
): TurnRead<Answer<P, "get">>[] {
    const owner = useOwner();
    const client = useQueryClient();
    const queries = requests.map(({ options, cacheKey }) => ({
        ...apiRead(owner, path, options, cacheKey),
        enabled: false,
    }));
    const results = useQueries({ queries });
    const reads = results.map((result) => ({
        ...shownAnswer<Answer<P, "get">>(result),
        updatedAt: result.dataUpdatedAt,
    }));
    const isDue = (index: number) => {
        const { dataUpdatedAt, errorUpdatedAt } = results[index]!;
        const answeredAt = Math.max(dataUpdatedAt, errorUpdatedAt);
        if (answeredAt >= beat) return false;
        const { data, error } = reads[index]!;
        return (
            data === undefined ||
            error !== undefined ||
            unsettled(data) ||
            answeredAt < beat - KEPT_MS ||
            !!client.getQueryState(queries[index]!.queryKey)?.isInvalidated
        );
    };
    const held = results.some(
        ({ error, errorUpdatedAt }) =>
            errorUpdatedAt >= beat && refusedByLimit(error),
    );
    const turn = held ? -1 : results.findIndex((_, index) => isDue(index));
    const next = results[turn];
    const key = next && hashKey(queries[turn]!.queryKey);
    const waiting = next?.fetchStatus === "idle";
    const read = useEffectEvent(() => {
        void next?.refetch({ cancelRefetch: false });
    });
    useEffect(() => {
        if (waiting) read();
    }, [waiting, key, beat]);
    return reads;
}
