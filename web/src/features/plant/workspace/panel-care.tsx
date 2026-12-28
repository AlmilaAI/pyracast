"use client";
import { useState } from "react";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useApiQuery } from "@/lib/api/query";
import { ActionForm, Select, formText } from "@/ui/form";
import { Resource } from "@/ui/resource";

const path =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/panel-care/";
const methods = {
    panel_washing: ["robot", "tractor", "crew", "rain"],
    snow_clearing: ["machine", "crew", "melt", "tracker"],
} as const;
const fields = ["panel_washing", "snow_clearing"] as const;

export function PanelCare({
    scope,
    editable,
    onChanged,
}: {
    scope: PlantScope;
    editable: boolean;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const resource = useApiQuery(path, { path: scope });
    const [saved, setSaved] = useState<{ revision: number; formKey: number }>();
    return (
        <section className="panel">
            <h2>{t("panelCare.title")}</h2>
            <Resource resource={resource} loading={t("loadingSection")}>
                {(care) => {
                    const revision = care.parameters_revision;
                    const formKey =
                        saved?.revision === revision ? saved.formKey : revision;
                    return (
                        <ActionForm
                            key={formKey}
                            submit={t("save")}
                            permitted={editable}
                            onSubmit={async (data) => {
                                try {
                                    const updated = await api.put(path, {
                                        path: scope,
                                        body: {
                                            parameters_revision: revision,
                                            panel_washing:
                                                methods.panel_washing.find(
                                                    (value) =>
                                                        value ===
                                                        formText(
                                                            data,
                                                            "panel_washing",
                                                        ),
                                                ) ?? null,
                                            snow_clearing:
                                                methods.snow_clearing.find(
                                                    (value) =>
                                                        value ===
                                                        formText(
                                                            data,
                                                            "snow_clearing",
                                                        ),
                                                ) ?? null,
                                        },
                                    });
                                    setSaved({
                                        revision: updated.parameters_revision,
                                        formKey,
                                    });
                                    resource.replace(updated);
                                } catch (error) {
                                    if (
                                        error instanceof ApiError &&
                                        error.code ===
                                            "plant_parameters_changed"
                                    )
                                        resource.retry();
                                    throw error;
                                }
                                return onChanged;
                            }}
                        >
                            <div className="form-grid">
                                {fields.map((field) => (
                                    <Select
                                        key={field}
                                        name={field}
                                        label={t(
                                            field === "panel_washing"
                                                ? "panelCare.washing"
                                                : "panelCare.snow",
                                        )}
                                        defaultValue={care[field] ?? ""}
                                    >
                                        <option value="">
                                            {t("panelCare.blank")}
                                        </option>
                                        {methods[field].map((method) => (
                                            <option key={method} value={method}>
                                                {t(`panelCare.${method}`)}
                                            </option>
                                        ))}
                                    </Select>
                                ))}
                            </div>
                        </ActionForm>
                    );
                }}
            </Resource>
        </section>
    );
}
