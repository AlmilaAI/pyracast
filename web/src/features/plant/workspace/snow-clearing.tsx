"use client";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { keys } from "@/lib/api/keys";
import { useApiQuery, useOwner } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { ActionForm, Select, formText } from "@/ui/form";
import { Resource } from "@/ui/resource";

const path =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/snow-clearing/";
const practices = [
    "machine",
    "crew",
    "both",
    "natural_only",
    "unknown",
] as const satisfies readonly components["schemas"]["SnowClearingEnum"][];

export function SnowClearing({
    scope,
    editable,
}: {
    scope: PlantScope;
    editable: boolean;
}) {
    const t = useTranslations("PlantWorkspace");
    const format = useFormat();
    const client = useQueryClient();
    const queryKey = keys.request(useOwner(), path, { path: scope });
    const resource = useApiQuery(path, { path: scope });
    // Keep the confirmation for our own save. A different server version starts a clean form.
    const [save, setSave] = useState<{
        key: string;
        from: string;
        to: string;
    }>();
    const current = resource.data?.version;
    const formKey =
        save && (save.from === current || save.to === current)
            ? save.key
            : current;
    const title = resource.data?.evidence ? t("snow.method") : t("snow.title");
    return (
        <section className="panel">
            <h2>{title}</h2>
            <Resource resource={resource} loading={t("loadingSection")}>
                {({ version, declaration, evidence }) => (
                    <ActionForm
                        key={formKey}
                        submit={t("save")}
                        permitted={editable}
                        onSubmit={async (data) => {
                            const value = formText(data, "declaration");
                            try {
                                const updated = await api.put(path, {
                                    path: scope,
                                    body: {
                                        version,
                                        declaration:
                                            practices.find(
                                                (code) => code === value,
                                            ) ?? null,
                                    },
                                });
                                await client.cancelQueries({
                                    queryKey,
                                    exact: true,
                                });
                                setSave({
                                    key: formKey ?? version,
                                    from: version,
                                    to: updated.version,
                                });
                                resource.replace(updated);
                            } catch (error) {
                                if (
                                    error instanceof ApiError &&
                                    error.code === "plant_parameters_changed"
                                )
                                    resource.retry();
                                throw error;
                            }
                        }}
                    >
                        <div className="form-grid">
                            <Select
                                name="declaration"
                                label={title}
                                hideLabel
                                disabled={!editable}
                                defaultValue={declaration ?? ""}
                            >
                                <option value="">
                                    {evidence
                                        ? t("snow.fromSource", {
                                              practice: t(
                                                  `snow.${evidence.practice}`,
                                              ),
                                          })
                                        : t("snow.unanswered")}
                                </option>
                                {practices.map((code) => (
                                    <option key={code} value={code}>
                                        {t(`snow.${code}`)}
                                    </option>
                                ))}
                            </Select>
                        </div>
                        {evidence && (
                            <a
                                href={evidence.source}
                                target="_blank"
                                rel="noreferrer"
                            >
                                {t("snow.source", {
                                    date: format.day(evidence.as_of),
                                })}
                            </a>
                        )}
                    </ActionForm>
                )}
            </Resource>
        </section>
    );
}
