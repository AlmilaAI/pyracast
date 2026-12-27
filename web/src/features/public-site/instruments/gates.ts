import { formatClock, plantDay } from "@/lib/format/time";
import { gateRuleIds, ruleOn, type MarketRuleBook } from "@/lib/market-rules";

export { formatClockMinutes as clock } from "@/lib/format/time";

const istanbul = "Europe/Istanbul";
const dayMinutes = 24 * 60;
export const deliveryHours = Array.from({ length: 24 }, (_, hour) => hour);

export function deliveryMinute(at: Date, deliveryDay: string): number {
    const localDay = plantDay(istanbul, 0, at);
    const [hour, minute] = formatClock(at, istanbul).split(":").map(Number);
    const dayStart = (day: string) => Date.parse(`${day}T00:00:00Z`);
    const days = (dayStart(localDay) - dayStart(deliveryDay)) / 86_400_000;
    return days * dayMinutes + hour! * 60 + minute!;
}

export function gatesOf(rules: MarketRuleBook, day: string) {
    const value = (
        id: keyof typeof gateRuleIds,
        unit: "clockMinutes" | "minutes" = "clockMinutes",
    ) => {
        const rule = ruleOn(rules, gateRuleIds[id], day);
        return rule?.unit === unit ? rule.value : undefined;
    };
    const offers = value("offers");
    const results = value("results");
    const plan = value("plan");
    const bilateral = value("bilateral");
    const intradayOpen = value("intradayOpen");
    const intradayGate = value("intradayGate", "minutes");
    const updateAfter = value("updateAfter", "minutes");
    if (
        offers === undefined ||
        results === undefined ||
        plan === undefined ||
        bilateral === undefined ||
        intradayOpen === undefined ||
        intradayGate === undefined ||
        updateAfter === undefined
    )
        return null;
    return {
        offers: offers - dayMinutes,
        results: results - dayMinutes,
        plan: plan - dayMinutes,
        bilateral: bilateral - dayMinutes,
        intradayOpen: intradayOpen - dayMinutes,
        intradayGate,
        planGate: intradayGate - updateAfter,
    };
}

type Gates = NonNullable<ReturnType<typeof gatesOf>>;

export function saleState(gates: Gates, at: number, hour: number) {
    const close = hour * 60 - gates.intradayGate;
    if (at < gates.offers)
        return { open: true, step: "offer", close: gates.offers } as const;
    if (at < gates.bilateral)
        return {
            open: false,
            step: "bilateral",
            opens: gates.intradayOpen,
            close: gates.bilateral,
        } as const;
    if (at < gates.intradayOpen)
        return {
            open: false,
            step: "wait",
            opens: gates.intradayOpen,
        } as const;
    if (at < close) return { open: true, step: "intraday", close } as const;
    return { open: false, step: "shut", close } as const;
}

export function planState(
    gates: Gates,
    at: number,
    hour: number,
    frozen = false,
) {
    const close = hour * 60 - gates.planGate;
    if (at < gates.plan)
        return { open: true, step: "first", close: gates.plan } as const;
    if (at >= close) return { open: false, step: "shut", close } as const;
    if (frozen) return { open: false, step: "frozen", close } as const;
    return { open: true, step: "update", close } as const;
}

export const midCountry = 35;

export function firstOpen(
    hours: readonly number[],
    state: (hour: number) => { open: boolean },
) {
    return hours.find((hour) => state(hour).open);
}

// Approximate daylight somewhere in Türkiye, from Iğdır to Gökçeada. With a
// longitude as `east`, mornings start only once the sun is up that far west.
export function sunHours(day: string, east = 44.5) {
    const date = new Date(`${day}T00:00:00Z`);
    const start = Date.UTC(date.getUTCFullYear(), 0, 0);
    const ordinal = (date.getTime() - start) / 86_400_000;
    const angle = (2 * Math.PI * (ordinal - 81)) / 365;
    const equation =
        9.87 * Math.sin(2 * angle) -
        7.53 * Math.cos(angle) -
        1.5 * Math.sin(angle);
    const declination = 0.4093 * Math.sin(angle);
    const latitude = ((declination > 0 ? 41 : 37) * Math.PI) / 180;
    const half =
        (Math.acos(
            (Math.sin(-0.01454) - Math.sin(latitude) * Math.sin(declination)) /
                (Math.cos(latitude) * Math.cos(declination)),
        ) *
            12) /
        Math.PI;
    const solarNoon = (longitude: number) =>
        15 - longitude / 15 - equation / 60;
    const rise = solarNoon(east) - half;
    const set = solarNoon(26) + half;
    return deliveryHours.filter(
        (hour) => hour + 1 > rise + 0.25 && hour < set - 0.25,
    );
}

const pad = (n: number) => String(n).padStart(2, "0");

export function hourSpan(hour: number) {
    return `${pad(hour)}:00–${pad(hour + 1)}:00`;
}

export function timeLeft(minutes: number) {
    const remaining = Math.max(0, Math.ceil(minutes));
    if (remaining < 60) return `${remaining} dk`;
    const hours = Math.floor(remaining / 60);
    const rest = remaining % 60;
    return rest ? `${hours} sa ${rest} dk` : `${hours} sa`;
}
