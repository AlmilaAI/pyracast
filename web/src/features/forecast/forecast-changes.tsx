"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { Forecast } from "@/lib/api";
import { turkishClockDative, turkishClockLocative } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";

export type Deadlines = NonNullable<Forecast["plan_deadlines"]>;

export type DeadlineItem = {
    kind: "sale" | "filing" | "intraday_open" | "revision" | "intraday";
    label: string;
    value: string;
};

const HOUR_MS = 3_600_000;
const POST_GATE_RETRY_LIMIT = 3;
const POST_GATE_RETRY_MS = [2_000, 4_000, 8_000] as const;

function serverTimeNow({ asOf, sentAt }: { asOf: string; sentAt: number }) {
    const server = Date.parse(asOf);
    return Number.isFinite(server)
        ? server + Math.max(0, Date.now() - sentAt)
        : Date.now();
}

export function useDeadlineClock(
    asOf: string,
    sentAt: number,
    gates: Deadlines | null | undefined,
    expires: number,
    refresh?: () => void,
    hourStarts: readonly number[] = [],
) {
    // Include the whole request in elapsed time so a slow response cannot extend a deadline.
    // Keep the first request when polling returns the same snapshot; never move backwards.
    const [anchor, setAnchor] = useState({ asOf, sentAt });
    const anchorMs = Date.parse(anchor.asOf);
    const nextMs = Date.parse(asOf);
    if (
        anchor.asOf !== asOf &&
        (!Number.isFinite(anchorMs) ||
            !Number.isFinite(nextMs) ||
            nextMs >= anchorMs)
    ) {
        setAnchor({ asOf, sentAt });
    }
    const [now, setNow] = useState(() => serverTimeNow(anchor));
    const highWater = useRef(now);
    const retryState = useRef<{
        planMs: number;
        attempts: number;
        inFlight: boolean;
    }>({ planMs: 0, attempts: 0, inFlight: false });
    const reload = useEffectEvent(() => refresh?.());
    const hoursKey = hourStarts.join("|");

    useEffect(() => {
        const serverMs = Date.parse(anchor.asOf);
        const initial = Math.max(highWater.current, serverTimeNow(anchor));
        highWater.current = initial;
        const wallStart = Date.now();
        const monoStart = performance.now();
        const read = () => {
            // Advance by the greater of wall-clock and monotonic elapsed time so sleep/wake resyncs
            // immediately while a backwards wall-clock adjustment cannot reopen closed gates.
            const elapsed = Math.max(
                Math.max(0, Date.now() - wallStart),
                Math.max(0, performance.now() - monoStart),
            );
            const current = Math.max(highWater.current, initial + elapsed);
            highWater.current = current;
            return current;
        };

        const plan = gates ? Date.parse(gates.plan) : NaN;
        if (Number.isFinite(plan)) {
            if (retryState.current.planMs !== plan) {
                retryState.current = {
                    planMs: plan,
                    attempts: 0,
                    inFlight: false,
                };
            } else if (Number.isFinite(serverMs) && serverMs >= plan) {
                retryState.current = {
                    planMs: plan,
                    attempts: 0,
                    inFlight: false,
                };
            } else {
                retryState.current.inFlight = false;
            }
        }

        let timer: ReturnType<typeof setTimeout> | undefined;
        let retryTimer: ReturnType<typeof setTimeout> | undefined;

        function maybeRefreshAcrossGate(current: number) {
            if (
                !Number.isFinite(plan) ||
                !Number.isFinite(serverMs) ||
                serverMs >= plan ||
                current < plan
            ) {
                return;
            }
            const state = retryState.current;
            if (state.inFlight || state.attempts >= POST_GATE_RETRY_LIMIT) {
                return;
            }
            const delay =
                state.attempts === 0
                    ? 0
                    : POST_GATE_RETRY_MS[
                          Math.min(
                              state.attempts - 1,
                              POST_GATE_RETRY_MS.length - 1,
                          )
                      ]!;
            state.inFlight = true;
            state.attempts += 1;
            if (delay === 0) {
                reload();
            } else {
                clearTimeout(retryTimer);
                retryTimer = setTimeout(() => {
                    reload();
                }, delay);
            }
        }

        function tick() {
            clearTimeout(timer);
            const current = read();
            setNow(current);
            maybeRefreshAcrossGate(current);
            if (document.hidden) return;
            if (!gates) {
                if (expires > current) {
                    timer = setTimeout(tick, Math.ceil(expires - current));
                }
                return;
            }
            const sale = Date.parse(gates.sale);
            const intradayOpen = Date.parse(gates.intraday_open);
            const day = Date.parse(gates.day_start);
            const endOfDay = day + 24 * HOUR_MS;
            const revLead = gates.revision_minutes * 60_000;
            const intraLead = gates.intraday_minutes * 60_000;
            const candidates: number[] = [
                sale,
                plan,
                intradayOpen,
                day,
                endOfDay,
            ];
            const parsedHours = hoursKey ? hoursKey.split("|").map(Number) : [];
            for (const start of parsedHours) {
                candidates.push(
                    start - revLead,
                    start - intraLead,
                    start + HOUR_MS,
                );
            }
            if (
                parsedHours.length === 0 &&
                current >= day &&
                current < endOfDay
            ) {
                const nextRev =
                    day +
                    (Math.floor((current + revLead - day) / HOUR_MS) + 1) *
                        HOUR_MS -
                    revLead;
                const nextIntra =
                    day +
                    (Math.floor((current + intraLead - day) / HOUR_MS) + 1) *
                        HOUR_MS -
                    intraLead;
                candidates.push(nextRev, nextIntra);
            }
            const next = candidates
                .filter(
                    (at) =>
                        Number.isFinite(at) && at > current && at <= endOfDay,
                )
                .sort((a, b) => a - b)[0];
            if (next != null) {
                timer = setTimeout(
                    tick,
                    Math.max(1, Math.ceil(next - current)),
                );
            }
        }

        tick();
        const wake = () => {
            if (!document.hidden) tick();
        };
        document.addEventListener("visibilitychange", wake);
        window.addEventListener("focus", wake);
        return () => {
            clearTimeout(timer);
            clearTimeout(retryTimer);
            document.removeEventListener("visibilitychange", wake);
            window.removeEventListener("focus", wake);
        };
    }, [anchor, gates, expires, hoursKey]);

    return now;
}

export function useBuiltDeadlines({
    enabled,
    gates,
    now,
    hourStarts,
    zone,
}: {
    enabled: boolean;
    gates: Deadlines | null | undefined;
    now: number;
    hourStarts: readonly number[];
    zone: string;
}): DeadlineItem[] {
    const locale = useLocale();
    const t = useTranslations("ForecastChanges");
    const format = useFormat();
    if (!enabled || !gates) return [];
    const sale = Date.parse(gates.sale);
    const plan = Date.parse(gates.plan);
    const intradayOpen = Date.parse(gates.intraday_open);
    const dayStart = Date.parse(gates.day_start);
    const isTr = locale === "tr";
    const clock = (at: string | number) => format.clock(at, zone);
    const dative = (hhmm: string) =>
        isTr ? hhmm + turkishClockDative(hhmm) : hhmm;
    const locative = (hhmm: string) =>
        isTr ? hhmm + turkishClockLocative(hhmm) : hhmm;

    if (now < sale) {
        return [
            {
                kind: "sale",
                label: t("saleLabel"),
                value: t("saleValue", { time: dative(clock(gates.sale)) }),
            },
        ];
    }
    if (now < plan) {
        return [
            {
                kind: "filing",
                label: t("filingLabel"),
                value: t("filingValue", { time: dative(clock(gates.plan)) }),
            },
        ];
    }
    if (now < intradayOpen) {
        return [
            {
                kind: "intraday_open",
                label: t("intradayOpenLabel"),
                value: t("intradayOpenValue", {
                    time: locative(clock(gates.intraday_open)),
                }),
            },
        ];
    }

    const revLead = gates.revision_minutes * 60_000;
    const intraLead = gates.intraday_minutes * 60_000;
    const items: DeadlineItem[] = [];
    const nextRev = hourStarts.find((start) => start - revLead > now);
    if (nextRev != null) {
        items.push({
            kind: "revision",
            label: t("revisionLabel", { hour: clock(nextRev) }),
            value: t("revisionValue", {
                time: dative(clock(nextRev - revLead)),
            }),
        });
    }
    if (now >= dayStart) {
        const nextIntra = hourStarts.find((start) => start - intraLead > now);
        if (nextIntra != null) {
            items.push({
                kind: "intraday",
                label: t("intradayLabel", { hour: clock(nextIntra) }),
                value: t("intradayValue", {
                    time: dative(clock(nextIntra - intraLead)),
                }),
            });
        }
    }
    return items;
}
