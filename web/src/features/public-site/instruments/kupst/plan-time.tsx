"use client";
import { useEffect, useState } from "react";
import { plantDay } from "@/lib/format/time";
import type { MarketRuleBook } from "@/lib/market-rules";
import {
    deliveryMinute,
    firstOpen,
    gatesOf,
    hourSpan,
    midCountry,
    planState,
    sunHours,
} from "../gates";

function nextHour(book: MarketRuleBook, now: Date) {
    for (const offset of [0, 1]) {
        const day = plantDay("Europe/Istanbul", offset, now);
        const gates = gatesOf(book, day);
        if (!gates) break;
        const at = deliveryMinute(now, day);
        const hour = firstOpen(sunHours(day, midCountry), (h) =>
            planState(gates, at, h),
        );
        if (hour !== undefined)
            return (offset ? "yarın " : "bugün ") + hourSpan(hour);
    }
    return null;
}

export function PlanTime({ book }: { book: MarketRuleBook }) {
    const [now, setNow] = useState<Date>();
    useEffect(() => {
        const wait = now ? 60000 - (now.getTime() % 60000) : 0;
        const timer = window.setTimeout(() => setNow(new Date()), wait);
        return () => window.clearTimeout(timer);
    }, [now]);
    const time = now && nextHour(book, now);
    return (
        time && (
            <div>
                Şu anda planını düzeltebileceğiniz ilk güneşli saat:{" "}
                <strong>{time}</strong> (yaklaşık, talimat veya kısıt yoksa).{" "}
                <a href="#hangi-plan">Son süre nasıl belirlenir?</a>
            </div>
        )
    );
}
