"use client";
import { useTranslations } from "next-intl";
import type { Region, RegionScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { ActionForm, AsyncButton, Field, formText } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { StatusTag } from "@/ui/vocabulary";
import { CoordinateField } from "@/features/portfolio/coordinate-field";
import { coordinateValue } from "@/features/portfolio/site-location";

type LocationRequest = components["schemas"]["LocationChangeOutput"];

const requestsPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/location-change-requests/";

export function RegionSettings({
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
    return (
        <section className="panel">
            <h2>{t("plantLocation")}</h2>
            <p>
                {t("currentLocation", {
                    latitude: format.recorded(region.latitude),
                    longitude: format.recorded(region.longitude),
                })}
            </p>
            <LocationRequests
                region={region}
                scope={scope}
                forecastsStopped={forecastsStopped}
                editable={editable}
            />
        </section>
    );
}

function LocationRequests({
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
    const requests = useApiQuery(requestsPath, { path: scope });
    return (
        <Resource resource={requests} loading={t("loadingRequests")}>
            {({ results: [latest] }) =>
                latest?.status === "pending" ? (
                    <PendingRequest
                        request={latest}
                        scope={scope}
                        editable={editable}
                    />
                ) : (
                    <>
                        {latest && (
                            <Outcome
                                request={latest}
                                timezone={region.timezone}
                                forecastsStopped={forecastsStopped}
                            />
                        )}
                        {editable && (
                            <details>
                                <summary>{t("requestLocationChange")}</summary>
                                <p>{t("approvalHelp")}</p>
                                <LocationRequestForm
                                    key={region.revision}
                                    region={region}
                                    scope={scope}
                                />
                            </details>
                        )}
                    </>
                )
            }
        </Resource>
    );
}

function LocationRequestForm({
    region,
    scope,
}: {
    region: Region;
    scope: RegionScope;
}) {
    const t = useTranslations("RegionSettings");
    const refresh = useRefresh();
    return (
        <ActionForm
            submit={t("submitLocationRequest")}
            onSubmit={async (data) => {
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
                return () => refresh.workspace(scope.tenant_id);
            }}
        >
            <div className="form-grid">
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
    const date = format.date(request.reviewed_at, timezone);
    return (
        <div role="status">
            <p>
                {request.status === "approved"
                    ? t("latestApproved", { date })
                    : request.status === "rejected"
                      ? t("latestRejected", { date })
                      : t("latestWithdrawn", { date })}
            </p>
            {request.status === "approved" && forecastsStopped && (
                <p>{t("forecastsStopped")}</p>
            )}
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
