"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { Forecast } from "@/lib/api";
import {
    fromPlantDay,
    shiftDay,
    turkishClockDative,
    turkishClockLocative,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import type { DayHour, DayMoment } from "./day-view";

const HOUR_MS = 3_600_000;
const MINUTE_MS = 60_000;
const ASKS_ACROSS_DEADLINE = 3;

type Answer = { answeredAt: string; sentAt: number };

// Counting from the request, a slow answer cannot extend a deadline.
function serverNow({ answeredAt, sentAt }: Answer) {
    const answered = Date.parse(answeredAt);
    return Number.isFinite(answered)
        ? answered + Math.max(0, Date.now() - sentAt)
        : Date.now();
}

function boundaries(
    now: number,
    { plan_deadlines: gates, date, timezone }: Forecast,
): number[] {
    const day = (offset: number) =>
        Date.parse(fromPlantDay(shiftDay(date, offset), timezone) ?? "");
    const ends = [day(0), day(1)];
    if (!gates) return ends;
    const start = Date.parse(gates.day_start);
    const hourly = [0, gates.revision_minutes, gates.intraday_minutes].map(
        (minutes) => {
            const lead = minutes * MINUTE_MS;
            const hours = Math.floor((now + lead - start) / HOUR_MS) + 1;
            return start + Math.max(hours, 0) * HOUR_MS - lead;
        },
    );
    return [
        Date.parse(gates.sale),
        Date.parse(gates.plan),
        Date.parse(gates.intraday_open),
        ...ends,
        ...hourly,
    ];
}

/** The server's clock as it runs on: it renders again at each boundary of the day and never goes back. */
export function useDayClock(
    forecast: Forecast,
    sentAt: number,
    refresh?: () => void,
): number {
    const { answered_at: answeredAt, plan_deadlines: gates } = forecast;
    const [answer, setAnswer] = useState<Answer>({ answeredAt, sentAt });
    if (answer.answeredAt !== answeredAt) setAnswer({ answeredAt, sentAt });
    const [now, setNow] = useState(() => serverNow(answer));
    const latest = useRef(now);
    const asks = useRef(0);
    const ask = useEffectEvent(() => refresh?.());
    const nextBoundary = useEffectEvent((current: number) =>
        Math.min(...boundaries(current, forecast).filter((at) => at > current)),
    );
    const plan = gates ? Date.parse(gates.plan) : NaN;

    useEffect(() => {
        const start = serverNow(answer);
        const steady = performance.now();
        // An answer made before the deadline holds no reference: ask again once it has passed.
        const early = Date.parse(answer.answeredAt) < plan;
        if (!early) asks.current = 0;
        let timer: ReturnType<typeof setTimeout> | undefined;
        let again: ReturnType<typeof setTimeout> | undefined;
        function tick() {
            clearTimeout(timer);
            // The steady clock stops while the device sleeps; the device's own may be set back.
            const current = Math.max(
                latest.current,
                serverNow(answer),
                start + performance.now() - steady,
            );
            latest.current = current;
            setNow(current);
            if (
                early &&
                current >= plan &&
                !again &&
                asks.current < ASKS_ACROSS_DEADLINE
            ) {
                again = setTimeout(() => {
                    asks.current += 1;
                    ask();
                }, asks.current * 2_000);
            }
            if (document.hidden) return;
            const next = nextBoundary(current);
            if (Number.isFinite(next))
                timer = setTimeout(tick, Math.ceil(next - current));
        }
        tick();
        document.addEventListener("visibilitychange", tick);
        window.addEventListener("focus", tick);
        return () => {
            clearTimeout(timer);
            clearTimeout(again);
            document.removeEventListener("visibilitychange", tick);
            window.removeEventListener("focus", tick);
        };
    }, [answer, plan]);
    return now;
}

export type Deadline = { label: string; value: string };

/** What the desk can still do for the day, the next thing first. */
export function useDeadlines(
    { gates, now, phase }: DayMoment,
    hours: readonly DayHour[],
    timezone: string,
): Deadline[] {
    const t = useTranslations("ForecastChanges");
    const turkish = useLocale() === "tr";
    const format = useFormat();
    if (!gates) return [];
    const clock = (at: string | number) => format.clock(at, timezone);
    const until = (at: string | number) =>
        clock(at) + (turkish ? turkishClockDative(clock(at)) : "");
    const opens = (at: string | number) =>
        clock(at) + (turkish ? turkishClockLocative(clock(at)) : "");
    if (now < Date.parse(gates.sale))
        return [
            {
                label: t("saleLabel"),
                value: t("saleValue", { time: until(gates.sale) }),
            },
        ];
    if (now < Date.parse(gates.plan))
        return [
            {
                label: t("filingLabel"),
                value: t("filingValue", { time: until(gates.plan) }),
            },
        ];
    if (now < Date.parse(gates.intraday_open))
        return [
            {
                label: t("intradayOpenLabel"),
                value: t("intradayOpenValue", {
                    time: opens(gates.intraday_open),
                }),
            },
        ];
    const next = (kind: "revision" | "intraday", minutes: number) => {
        const lead = minutes * MINUTE_MS;
        const hour = hours.find(({ startMs }) => startMs - lead > now);
        return hour
            ? [
                  {
                      label: t(`${kind}Label`, { hour: clock(hour.startMs) }),
                      value: t(`${kind}Value`, {
                          time: until(hour.startMs - lead),
                      }),
                  },
              ]
            : [];
    };
    return [
        ...next("revision", gates.revision_minutes),
        ...(phase === "today" ? next("intraday", gates.intraday_minutes) : []),
    ];
}
