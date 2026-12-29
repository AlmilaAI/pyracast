import type { Plant, Site } from "@/lib/api";

function currentOrPast<T extends { state: string }>(
    rows?: readonly T[],
): T | undefined {
    return (
        rows?.find((row) => row.state === "current") ??
        rows?.find((row) => row.state === "past")
    );
}

export function isNeverApprovedPlant(
    status: Site["status"],
    plant: Pick<Plant, "current_configuration"> | null,
): boolean {
    return (
        !plant ||
        ((status === "pending" || status === "rejected") &&
            !plant.current_configuration)
    );
}

export function isUnlicensedPlant(plant: Pick<Plant, "regime">): boolean {
    return currentOrPast(plant.regime?.rows)?.licence_kind === "unlicensed";
}

export function isErrorCostAvailable(
    timezone: string,
    plant: Pick<Plant, "regime" | "capacity">,
): boolean {
    return (
        timezone === "Europe/Istanbul" &&
        !isUnlicensedPlant(plant) &&
        currentOrPast(plant.capacity.rows)?.storage.present !== true
    );
}
