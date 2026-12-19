import type { Tenant } from "@/lib/api";
import type { components } from "@/lib/schema";

export type PaginatedTenantList =
    components["schemas"]["PaginatedTenantOutputList"];

export function mergeCreatedWorkspace(
    current: PaginatedTenantList | undefined,
    created: Tenant,
): PaginatedTenantList {
    if (!current) {
        return { count: 1, next: null, previous: null, results: [created] };
    }
    const exists = current.results.some((row) => row.id === created.id);
    const results = exists
        ? current.results.map((row) => (row.id === created.id ? created : row))
        : [...current.results, created];
    return { ...current, count: results.length, results };
}

export function findAppearedWorkspaces(
    knownIds: ReadonlySet<number>,
    refreshed: readonly Tenant[],
): Tenant[] {
    return refreshed.filter((row) => !knownIds.has(row.id));
}
