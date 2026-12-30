"use client";
import { useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { MS_PER_HOUR } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
import { ActionForm, formText, Select } from "@/ui/form";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { OutageRow } from "./model";

type Setting = components["schemas"]["PriceStopsOutput"];

function PriceStopsSetting({
    setting,
    scope,
    onChanged,
}: {
    setting: Setting;
    scope: PlantScope;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PriceStops");
    const common = useTranslations("Outages");
    const { manage } = useWorkspaceCapabilities();
    const [chosen, setChosen] = useState<string>();
    const saved = setting.automatic ? "automatic" : "off";
    if (!manage)
        return (
            <p>
                {t("nextDay")}: {t(saved)}
            </p>
        );
    return (
        <ActionForm
            submit={common("save")}
            variant="secondary"
            onSubmit={async (data) => {
                await api.put(
                    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/price-stops/",
                    {
                        path: scope,
                        body: {
                            automatic:
                                formText(data, "price_stops") === "automatic",
                        },
                    },
                );
                return async () => {
                    await onChanged();
                    setChosen(undefined);
                };
            }}
        >
            <Select
                label={t("nextDay")}
                name="price_stops"
                value={chosen ?? saved}
                onChange={(event) => setChosen(event.target.value)}
            >
                <option value="automatic">{t("automatic")}</option>
                <option value="off">{t("off")}</option>
            </Select>
        </ActionForm>
    );
}

const hoursOf = ({ starts_at, ends_at }: OutageRow) =>
    ends_at ? (Date.parse(ends_at) - Date.parse(starts_at)) / MS_PER_HOUR : 0;

/** The stops that the system entered because of the price, apart from the plant's outages. */
export function PriceStops({
    stops,
    setting,
    scope,
    card,
    onChanged,
}: {
    stops: readonly OutageRow[];
    setting: Setting | undefined;
    scope: PlantScope;
    card: (outage: OutageRow) => ReactNode;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PriceStops");
    if (!stops.length && !setting) return null;
    return (
        <details>
            <summary>
                {t("title", {
                    hours: stops.reduce((sum, stop) => sum + hoursOf(stop), 0),
                })}
            </summary>
            {setting && (
                <PriceStopsSetting
                    setting={setting}
                    scope={scope}
                    onChanged={onChanged}
                />
            )}
            {stops.map(card)}
        </details>
    );
}
