import type { Plant } from "@/lib/api";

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
    return details === capacity
        ? details
        : { ...details, capacity: capacity.capacity };
}
