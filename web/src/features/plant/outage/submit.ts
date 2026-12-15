import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { contentOf } from "./change";
import type { OutageChange } from "./model";

function proposalBody(change: OutageChange) {
    return {
        ...contentOf(change),
        ...(change.action === "create"
            ? {}
            : { expected_revision: change.outage.revision }),
    };
}

export async function submitOutageChange(
    scope: PlantScope,
    change: OutageChange,
    { key, direct }: { key: string; direct: boolean },
) {
    if (!direct)
        return api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/change-requests/incidents/",
            {
                path: scope,
                body: { ...proposalBody(change), idempotency_key: key },
            },
        );
    if (change.action === "create") {
        await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/",
            { path: scope, body: { ...change.values, idempotency_key: key } },
        );
        return null;
    }
    const path = { ...scope, incident_id: change.outage.id };
    const expected_revision = change.outage.revision;
    if (change.action === "update")
        await api.put(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/",
            {
                path,
                body: { ...change.values, expected_revision },
            },
        );
    else if (change.action === "resolve")
        await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/resolve/",
            {
                path,
                body: { expected_revision, ends_at: change.ends_at },
            },
        );
    else
        await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/cancel/",
            {
                path,
                body: { expected_revision },
            },
        );
    return null;
}
