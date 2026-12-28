"use client";
import { useState } from "react";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useApiQuery } from "@/lib/api/query";
import type { components } from "@/lib/schema";
import { ActionForm, Select } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";

const path =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/panel-care/";
const washing = ["robot", "tractor", "crew", "rain"] as const;
const clearing = ["machine", "crew", "melt", "tracker"] as const;
const fields = ["panel_washing", "snow_clearing"] as const;
type Answers = Pick<
    components["schemas"]["PanelCare"],
    (typeof fields)[number]
>;

function pairKey(value: Answers) {
    return `${value.panel_washing ?? ""}/${value.snow_clearing ?? ""}`;
}

export function PanelCare({
    scope,
    editable,
    tracking,
    onChanged,
}: {
    scope: PlantScope;
    editable: boolean;
    tracking: boolean;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const resource = useApiQuery(path, { path: scope });
    const [draft, setDraft] = useState<{
        base: string;
        values: Answers;
    } | null>(null);
    const [formKey, resetForm] = useState(0);
    return (
        <section className="panel">
            <h2>{t("panelCare.title")}</h2>
            <Resource resource={resource} loading={t("loadingSection")}>
                {(care) => {
                    const base = pairKey(care);
                    const conflict = !!draft && draft.base !== base;
                    const values = draft?.values ?? care;
                    const trackerAvailable =
                        tracking || care.snow_clearing === "tracker";
                    return (
                        <>
                            {conflict && (
                                <Notice error focus>
                                    <p>{t("panelCare.conflict")}</p>
                                    <button
                                        type="button"
                                        onClick={() => {
                                            setDraft(null);
                                            resetForm(formKey + 1);
                                        }}
                                    >
                                        {t("panelCare.loadSaved")}
                                    </button>
                                </Notice>
                            )}
                            <ActionForm
                                key={formKey}
                                submit={t("save")}
                                permitted={editable && !conflict}
                                onSubmit={async () => {
                                    try {
                                        const updated = await api.put(path, {
                                            path: scope,
                                            body: {
                                                panel_washing:
                                                    values.panel_washing,
                                                snow_clearing:
                                                    values.snow_clearing,
                                                parameters_revision:
                                                    care.parameters_revision,
                                            },
                                        });
                                        resource.replace(updated);
                                        setDraft(null);
                                    } catch (error) {
                                        if (
                                            error instanceof ApiError &&
                                            error.code ===
                                                "plant_parameters_changed"
                                        ) {
                                            const refreshed =
                                                await resource.reload();
                                            if (pairKey(refreshed) !== base) {
                                                setDraft({ base, values });
                                                return "held";
                                            }
                                        }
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
                                            value={values[field] ?? ""}
                                            onChange={({ currentTarget }) => {
                                                const methods =
                                                    field === "panel_washing"
                                                        ? washing
                                                        : clearing;
                                                const value =
                                                    methods.find(
                                                        (method) =>
                                                            method ===
                                                            currentTarget.value,
                                                    ) ?? null;
                                                setDraft({
                                                    base: draft?.base ?? base,
                                                    values: {
                                                        ...values,
                                                        [field]: value,
                                                    },
                                                });
                                            }}
                                        >
                                            <option value="">
                                                {t("panelCare.blank")}
                                            </option>
                                            {(field === "panel_washing"
                                                ? washing
                                                : clearing
                                            )
                                                .filter(
                                                    (method) =>
                                                        method !== "tracker" ||
                                                        trackerAvailable ||
                                                        values.snow_clearing ===
                                                            "tracker",
                                                )
                                                .map((method) => (
                                                    <option
                                                        key={method}
                                                        value={method}
                                                        disabled={
                                                            method ===
                                                                "tracker" &&
                                                            !trackerAvailable
                                                        }
                                                    >
                                                        {t(
                                                            `panelCare.${method}`,
                                                        )}
                                                    </option>
                                                ))}
                                        </Select>
                                    ))}
                                </div>
                            </ActionForm>
                        </>
                    );
                }}
            </Resource>
        </section>
    );
}
