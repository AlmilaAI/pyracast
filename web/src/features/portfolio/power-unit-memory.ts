import type { PlantSection } from "@/lib/routes";

const KEY = "pyracast.arrival";
const LANDING_ROUTE = /^\/app\/w\/(\d+)\/plants\/(\d+)(?:\/forecast)?\/?$/;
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

const token = (t: number, r: number) => `${t}:${r}`;

export const markCreatedPlantArrival = (t: number, r: number): void => {
    arrival(token(t, r));
};

export const consumeCreatedPlantArrival = (
    t: number,
    r: number,
    section: PlantSection,
): boolean => {
    if (arrival() !== token(t, r)) return false;
    arrival("");
    return section === "forecast";
};

export const clearCreatedPlantArrivalFor = (t: number, r: number): void => {
    if (arrival() === token(t, r)) arrival("");
};

export const discardAbandonedPlantArrival = (pathname: string): void => {
    const current = arrival();
    if (!current) return;
    const match = LANDING_ROUTE.exec(pathname);
    if (!match || `${match[1]}:${match[2]}` !== current) arrival("");
};
