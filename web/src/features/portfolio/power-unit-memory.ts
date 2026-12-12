import type { PowerUnit } from "./registration-draft";

const sessionPowerUnits = new Map<number, PowerUnit>();

export function rememberPlantPowerUnit(plantId: number, unit: PowerUnit): void {
    sessionPowerUnits.set(plantId, unit);
}

export function plantPowerUnit(
    plantId: number,
    fallback: PowerUnit,
): PowerUnit {
    return sessionPowerUnits.get(plantId) ?? fallback;
}
