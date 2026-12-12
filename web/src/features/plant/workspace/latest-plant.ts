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
    const serverRegimeRev = server.regime?.revision ?? 0;
    const savedRegimeRev = saved.regime?.revision ?? 0;
    const regime =
        serverRegimeRev === savedRegimeRev
            ? details.regime
            : serverRegimeRev > savedRegimeRev
              ? server.regime
              : saved.regime;
    if (details === capacity && details.regime === regime) return details;
    return {
        ...details,
        capacity: capacity.capacity,
        regime,
    };
}
