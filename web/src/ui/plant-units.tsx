"use client";
import { createContext, useContext } from "react";
import type { components } from "@/lib/schema";

export type DisplayUnits = components["schemas"]["DisplayUnitsOutput"];

export function sameDisplayUnits(a: DisplayUnits, b: DisplayUnits): boolean {
    return (
        a.regime === b.regime &&
        a.energy === b.energy &&
        a.power === b.power &&
        a.dc_power === b.dc_power &&
        a.ac_power === b.ac_power &&
        a.scale === b.scale &&
        a.summary_decimals === b.summary_decimals &&
        a.hourly_decimals === b.hourly_decimals
    );
}

export function displayUnitsKey(units: DisplayUnits): string {
    return `${units.regime}:${units.energy}:${units.scale}:${units.summary_decimals}:${units.hourly_decimals}`;
}

export const PlantUnits = createContext<DisplayUnits | null>(null);

export function usePlantUnits(): DisplayUnits {
    const units = useContext(PlantUnits);
    if (!units) throw new Error("A plant screen needs its display units.");
    return units;
}
