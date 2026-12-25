import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { stopTomorrow } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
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
        timezone,
        confirmLargeUpdate = false,
    }: {
        key: string;
        direct: boolean;
        timezone: string;
        confirmLargeUpdate?: boolean;
    },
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
    const receiptOf = (saved: components["schemas"]["IncidentOutput"]) =>
        forecastUpdateReceipt(saved, scope, stopTomorrow(saved, timezone));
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
                    ...confirm,
                    idempotency_key: key,
                },
            },
        );
        return {
            proposal: null,
            forecastUpdate: receiptOf(incident),
        };
    }
    const path = { ...scope, incident_id: change.outage.id };
    const expected_revision = change.outage.revision;
    if (change.action === "update") {
        const incident = await api.put(
            "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/",
            {
                path,
                body: { ...change.values, ...confirm, expected_revision },
            },
        );
        return {
            proposal: null,
            forecastUpdate: receiptOf(incident),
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
                    ...confirm,
                },
            },
        );
        return {
            proposal: null,
            forecastUpdate: receiptOf(incident),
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
        forecastUpdate: receiptOf(incident),
    };
}
