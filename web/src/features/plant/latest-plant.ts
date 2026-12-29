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

export function latestPlant(server: Plant, saved?: Plant): Plant {
    if (!saved) return server;
    const details =
        server.parameters_revision >= saved.parameters_revision
            ? server
            : saved;
    const capacity =
        server.capacity.revision === saved.capacity.revision
            ? details
            : server.capacity.revision > saved.capacity.revision
              ? server
              : saved;
    const serverRegimeRev = server.regime?.revision ?? 0;
    const savedRegimeRev = saved.regime?.revision ?? 0;
    const regimeSource =
        serverRegimeRev === savedRegimeRev
            ? details
            : serverRegimeRev > savedRegimeRev
              ? server
              : saved;
    const regime = regimeSource.regime;
    const unitsSource =
        serverRegimeRev !== savedRegimeRev
            ? regimeSource
            : server.capacity.revision !== saved.capacity.revision
              ? capacity
              : details;
    if (
        details === capacity &&
        details.regime === regime &&
        details.display_units === unitsSource.display_units
    )
        return details;
    return {
        ...details,
        capacity: capacity.capacity,
        regime,
        display_units: unitsSource.display_units,
    };
}
