import type { SystemDirection } from "@/lib/imbalance";
import sample from "./market-days.json";

// A client import downloads all 620 hours: browser code takes them from load-prices.

const directions: Readonly<Record<number, SystemDirection>> = {
    1: "deficit",
    0: "balanced",
    [-1]: "surplus",
};

export type MarketHour = {
    hour: number;
    dayAheadPrice: number;
    systemMarginalPrice: number;
    direction: SystemDirection;
};

export const marketSample = {
    source: sample.source,
    period: sample.period,
    dates: Object.keys(sample.days),
};

export function marketHours(
    day: string,
    firstHour = sample.period.firstHour,
    lastHour = sample.period.lastHour,
): MarketHour[] {
    if (!Object.hasOwn(sample.days, day)) return [];
    return sample.days[day as keyof typeof sample.days].flatMap(
        ([ptf, smf, direction], index) => {
            const hour = sample.period.firstHour + index;
            return hour >= firstHour && hour <= lastHour
                ? [
                      {
                          hour,
                          dayAheadPrice: ptf!,
                          systemMarginalPrice: smf!,
                          direction: directions[direction!]!,
                      },
                  ]
                : [];
        },
    );
}
