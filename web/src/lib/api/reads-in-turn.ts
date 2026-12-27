"use client";
import { hashKey, useQueries, useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent } from "react";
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
    const client = useQueryClient();
    const queries = requests.map(({ options, cacheKey }) => ({
        ...apiRead(owner, path, options, cacheKey),
        enabled: false,
    }));
    const results = useQueries({ queries });
    const reads = results.map((result, index) => ({
        ...shownAnswer<Answer<P, "get">>(result),
        updatedAt: result.dataUpdatedAt,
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
        results.some(({ fetchStatus }) => fetchStatus !== "idle") ||
        answeredAt.filter((at) => at >= beat).length >= MOST_IN_A_BEAT ||
        results.some(
            ({ error, errorUpdatedAt }) =>
                errorUpdatedAt >= beat && refusedByLimit(error),
        );
    // The longest unread first, or the head of a long list would keep the rest waiting for ever.
    const [turn = -1] = results
        .map((_, index) => index)
        .filter((index) => !held && isDue(index))
        .sort((a, b) => answeredAt[a]! - answeredAt[b]!);
    const next = results[turn];
    const key = next && hashKey(queries[turn]!.queryKey);
    const read = useEffectEvent(() => {
        void next?.refetch({ cancelRefetch: false });
    });
    useEffect(() => {
        if (key) read();
    }, [key, beat]);
    return reads;
}
