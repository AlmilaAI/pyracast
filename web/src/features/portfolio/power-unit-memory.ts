import type { PowerUnit } from "./registration-draft";

const KEY = "pyracast.arrival";
const units = new Map<number, PowerUnit>();
let mem = "";

function arrival(next?: string): string {
    try {
        const s = typeof sessionStorage < "u" ? sessionStorage : null;
        if (next === undefined) return s?.getItem(KEY) ?? mem;
        if (next) s?.setItem(KEY, next);
        else s?.removeItem(KEY);
    } catch {
        // Storage unavailable; mem keeps the marker in memory.
    }
    return (mem = next ?? mem);
}

const token = (t: number, r?: number) => `${t}:${r ?? "n"}`;

export const rememberPlantPowerUnit = (id: number, unit: PowerUnit): void => {
    units.set(id, unit);
};

export const plantPowerUnit = (id: number, fallback: PowerUnit): PowerUnit =>
    units.get(id) ?? fallback;

export const markCreatedPlantArrival = (t: number, r?: number): void => {
    arrival(token(t, r));
};

export const consumeCreatedPlantArrival = (t: number, r?: number): boolean =>
    arrival() === token(t, r) && (arrival(""), true);
