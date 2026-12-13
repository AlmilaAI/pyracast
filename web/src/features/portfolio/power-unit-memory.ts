import type { PowerUnit } from "./registration-draft";

const sessionPowerUnits = new Map<number, PowerUnit>();
const pendingArrivals = new Set<number>();
const severalDirectionPlants = new Set<number>();

export function rememberPlantPowerUnit(plantId: number, unit: PowerUnit): void {
    sessionPowerUnits.set(plantId, unit);
}

export function plantPowerUnit(
    plantId: number,
    fallback: PowerUnit,
): PowerUnit {
    return sessionPowerUnits.get(plantId) ?? fallback;
}

export function rememberCreatedPlant(
    plantId: number,
    severalDirections: boolean,
): void {
    pendingArrivals.add(plantId);
    if (severalDirections) severalDirectionPlants.add(plantId);
    else severalDirectionPlants.delete(plantId);
}

export function consumeCreatedPlantArrival(plantId: number): boolean {
    return pendingArrivals.delete(plantId);
}

export function wasCreatedSeveralDirections(plantId: number): boolean {
    return severalDirectionPlants.has(plantId);
}
