"use client";
import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import type { Region, RegionScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { ActionForm, AsyncButton, Field, formText } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { StatusTag } from "@/ui/vocabulary";
import {
    CoordinateField,
    CoordinateMapLink,
} from "@/features/portfolio/coordinate-field";
import {
    canonicalCoordinate,
    coordinateValue,
} from "@/features/portfolio/site-location";

type LocationRequest = components["schemas"]["LocationChangeOutput"];

const requestsPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/";

export function RegionSettings(props: {
    region: Region;
    scope: RegionScope;
    forecastsStopped: boolean;
    editable: boolean;
}) {
    return <LocationSetting key={props.region.revision} {...props} />;
}

function LocationSetting({
    region,
    scope,
    forecastsStopped,
    editable,
}: {
    region: Region;
    scope: RegionScope;
    forecastsStopped: boolean;
    editable: boolean;
}) {
    const t = useTranslations("RegionSettings");
    const format = useFormat();
    const headingId = useId();
    const formId = useId();
    const requests = useApiQuery(requestsPath, { path: scope });
    const [open, setOpen] = useState<boolean | null>(null);
    const [submitting, setSubmitting] = useState(false);
    const pending = requests.data?.results[0]?.status === "pending";
    const editing = editable && !pending && (open === true || submitting);
    const mounted = editable && !pending && (open !== null || submitting);
    return (
        <section className="location-setting" aria-labelledby={headingId}>
            <h3 id={headingId} className="sr-only">
                {t("plantLocation")}
            </h3>
            <div className="location-setting-row">
                <span>
                    {t("currentLocation", {
                        latitude: format.recorded(region.latitude),
                        longitude: format.recorded(region.longitude),
                    })}
                </span>
                {editable && requests.data && !pending && (
                    <button
                        type="button"
                        className="text-button"
                        aria-expanded={editing}
                        aria-controls={formId}
                        disabled={submitting}
                        onClick={() => setOpen(!editing)}
                    >
                        {t("requestLocationChange")}
                    </button>
                )}
            </div>
            <Resource resource={requests} loading={t("loadingRequests")}>
                {({ results: [row] }) =>
                    row?.status === "pending" ? (
                        <PendingRequest
                            request={row}
                            scope={scope}
                            editable={editable}
                        />
                    ) : (
                        <>
                            {row && (
                                <Outcome
                                    request={row}
                                    timezone={region.timezone}
                                    forecastsStopped={forecastsStopped}
                                />
                            )}
                            {mounted && (
                                <div
                                    id={formId}
                                    className="location-request-form"
                                    hidden={!editing}
                                >
                                    <p className="fine">{t("approvalHelp")}</p>
                                    <LocationRequestForm
                                        region={region}
                                        scope={scope}
                                        onPendingChange={setSubmitting}
                                    />
                                </div>
                            )}
                        </>
                    )
                }
            </Resource>
        </section>
    );
}

function LocationRequestForm({
    region,
    scope,
    onPendingChange,
}: {
    region: Region;
    scope: RegionScope;
    onPendingChange: (busy: boolean) => void;
}) {
    const t = useTranslations("RegionSettings");
    const refresh = useRefresh();
    const [coords, setCoords] = useState({
        latitude: String(canonicalCoordinate(region.latitude)),
        longitude: String(canonicalCoordinate(region.longitude)),
    });
    return (
        <ActionForm
            submit={t("submitLocationRequest")}
            onSubmit={async (data) => {
                onPendingChange(true);
                try {
                    await api.post(requestsPath, {
                        path: scope,
                        body: {
                            latitude: coordinateValue(
                                "latitude",
                                formText(data, "latitude"),
                            ),
                            longitude: coordinateValue(
                                "longitude",
                                formText(data, "longitude"),
                            ),
                            reason: formText(data, "reason"),
                            expected_revision: region.revision,
                        },
                    });
                    return async () => {
                        try {
                            await refresh.workspace(scope.tenant_id);
                        } finally {
                            onPendingChange(false);
                        }
                    };
                } catch (error) {
                    onPendingChange(false);
                    throw error;
                }
            }}
        >
            <div
                className="form-grid"
                onInput={(event) => {
                    const target = event.target;
                    if (!(target instanceof HTMLInputElement)) return;
                    if (
                        target.name === "latitude" ||
                        target.name === "longitude"
                    ) {
                        const axis = target.name;
                        const value = target.value;
                        setCoords((current) => ({ ...current, [axis]: value }));
                    }
                }}
            >
                <CoordinateField
                    axis="latitude"
                    label={t("latitude")}
                    defaultValue={region.latitude}
                />
                <CoordinateField
                    axis="longitude"
                    label={t("longitude")}
                    defaultValue={region.longitude}
                />
                <CoordinateMapLink
                    latitude={coords.latitude}
                    longitude={coords.longitude}
                />
                <Field
                    label={t("reasonOptional")}
                    name="reason"
                    maxLength={1000}
                />
            </div>
        </ActionForm>
    );
}

function Outcome({
    request,
    timezone,
    forecastsStopped,
}: {
    request: LocationRequest;
    timezone: string;
    forecastsStopped: boolean;
}) {
    const t = useTranslations("RegionSettings");
    const format = useFormat();
    if (
        request.status === "withdrawn" ||
        (request.status === "approved" && !forecastsStopped)
    )
        return null;
    const date = format.date(request.reviewed_at, timezone);
    return (
        <div role="status">
            <p>
                {request.status === "approved"
                    ? t("forecastsStopped")
                    : t("latestRejected", { date })}
            </p>
            {request.decision_reason && (
                <p>{t("decisionNote", { reason: request.decision_reason })}</p>
            )}
        </div>
    );
}

function PendingRequest({
    request,
    scope,
    editable,
}: {
    request: LocationRequest;
    scope: RegionScope;
    editable: boolean;
}) {
    const t = useTranslations("RegionSettings");
    const format = useFormat();
    const refresh = useRefresh();
    return (
        <div className="button-group">
            <StatusTag group="LocationChangeStatus" value={request.status} />
            <span>
                {t("requestedLocation", {
                    latitude: format.recorded(request.latitude),
                    longitude: format.recorded(request.longitude),
                })}
            </span>
            {editable && (
                <AsyncButton
                    variant="secondary"
                    onClick={async () => {
                        await api.post(
                            "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/{request_id}/withdraw/",
                            { path: { ...scope, request_id: request.id } },
                        );
                        await refresh.workspace(scope.tenant_id);
                    }}
                >
                    {t("withdraw")}
                </AsyncButton>
            )}
        </div>
    );
}
