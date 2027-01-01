import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import {
    forecastUpdateReceipt,
    type ForecastUpdateReceipt,
} from "@/ui/forecast-update-feedback";
import { contentOf } from "./change";
import type { Proposal } from "./loss-placement";
import type { OutageChange } from "./model";

export type SubmitOutageResult = {
    proposal: Proposal | null;
    forecastUpdate: ForecastUpdateReceipt | null;
};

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
    {
        key,
        direct,
        confirmLargeUpdate = false,
    }: { key: string; direct: boolean; confirmLargeUpdate?: boolean },
): Promise<SubmitOutageResult> {
    const confirm = confirmLargeUpdate ? { confirm_large_update: true } : {};
    if (!direct) {
        const proposal = await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/change-requests/incidents/",
            {
                path: scope,
                body: {
                    ...proposalBody(change),
                    ...confirm,
                    idempotency_key: key,
                },
            },
        );
        return { proposal, forecastUpdate: null };
    }
    if (change.action === "create") {
        const incident = await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/",
            {
                path: scope,
                body: {
                    ...change.values,
                    ...(change.further?.length
                        ? { further_periods: change.further }
                        : {}),
                    stations: change.stations,
                    ...confirm,
                    idempotency_key: key,
                },
            },
        );
        return {
            proposal: null,
            forecastUpdate: forecastUpdateReceipt(incident, scope),
        };
    }
    const path = { ...scope, incident_id: change.outage.id };
    const expected_revision = change.outage.revision;
    if (change.action !== "cancel" && change.stations_asked?.length) {
        const incident = await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/still-open/",
            {
                path,
                body: {
                    expected_revision,
                    question: "ran_over",
                    stations: change.stations_asked,
                    ends_at:
                        change.action === "update"
                            ? change.values.ends_at
                            : change.ends_at,
                    ...confirm,
                },
            },
        );
        return {
            proposal: null,
            forecastUpdate: forecastUpdateReceipt(incident, scope),
        };
    }
    if (change.action === "update") {
        const incident = await api.put(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/",
            {
                path,
                body: {
                    ...change.values,
                    stations: change.stations,
                    ...confirm,
                    expected_revision,
                },
            },
        );
        return {
            proposal: null,
            forecastUpdate: forecastUpdateReceipt(incident, scope),
        };
    }
    if (change.action === "resolve") {
        const incident = await api.post(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/resolve/",
            {
                path,
                body: {
                    expected_revision,
                    ends_at: change.ends_at,
                    stations_back: change.stations_back,
                    available_dc_mw: change.available_dc_mw,
                    ...confirm,
                },
            },
        );
        return {
            proposal: null,
            forecastUpdate: forecastUpdateReceipt(incident, scope),
        };
    }
    const incident = await api.post(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/cancel/",
        {
            path,
            body: { expected_revision, ...confirm },
        },
    );
    return {
        proposal: null,
        forecastUpdate: forecastUpdateReceipt(incident, scope),
    };
}
