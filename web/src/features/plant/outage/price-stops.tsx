"use client";
import { useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";
import { decimalValue } from "@/features/portfolio/decimal";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { ambiguousThousandsDot } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { MS_PER_HOUR } from "@/lib/outage-days";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { AppLink } from "@/ui/app-link";
import { ActionForm, Field, formText, Select } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { thousandsDotText } from "@/ui/thousands-dot-warning";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { OutageRow } from "./model";

type Setting = components["schemas"]["ListedPriceStopsOutput"];

/** Reads a price in TL/MWh. It has at most two decimals, so three digits after a dot or a comma are thousands in
 * either language. */
function useEnteredPrice() {
    const t = useTranslations("PriceStops");
    const numbers = useTranslations("PlantConfiguration");
    const format = useFormat();
    return (text: string) => {
        const refuse = (message: string) =>
            new ApiError(message, { fields: { limit: message } });
        const thousands = ambiguousThousandsDot(
            text,
            1000,
            undefined,
            null,
            "en",
        );
        if (thousands)
            throw refuse(
                thousandsDotText(
                    thousands,
                    "TL/MWh",
                    format,
                    numbers,
                    undefined,
                    false,
                ),
            );
        const price = decimalValue(text);
        if (price === undefined || Number.isNaN(price))
            throw refuse(t("enterPrice"));
        return price;
    };
}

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
    const format = useFormat();
    const enteredPrice = useEnteredPrice();
    const [chosen, setChosen] = useState<string>();
    const { limit } = setting;
    const saved =
        limit !== null ? "ownLimit" : setting.automatic ? "automatic" : "off";
    if (!manage)
        return (
            <p>
                {t("nextDay")}:{" "}
                {limit === null
                    ? t(saved)
                    : t("upTo", { limit: format.recorded(limit) })}
            </p>
        );
    const choice = chosen ?? saved;
    return (
        <ActionForm
            submit={common("save")}
            variant="secondary"
            onSubmit={async (data) => {
                const entered = formText(data, "price_stops");
                await api.put(
                    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/price-stops/",
                    {
                        path: scope,
                        body: {
                            automatic: entered !== "off",
                            limit:
                                entered === "ownLimit"
                                    ? enteredPrice(formText(data, "limit"))
                                    : null,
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
                value={choice}
                onChange={(event) => setChosen(event.target.value)}
            >
                {setting.market_paid && (
                    <option value="automatic">{t("automatic")}</option>
                )}
                <option value="ownLimit">{t("ownLimit")}</option>
                <option value="off">{t("off")}</option>
            </Select>
            {choice === "ownLimit" && (
                <Field
                    key={limit}
                    name="limit"
                    label={t("highestPrice")}
                    inputMode="decimal"
                    required
                    defaultValue={format.editableDecimal(limit)}
                />
            )}
        </ActionForm>
    );
}

/** On what the stops rest, and what it cost where the plant ran all the same. */
function RunsAtLowPrices({
    runs: { grid_fee: fee, loss, always_ran: alwaysRan },
    scope,
}: {
    runs: NonNullable<Setting["runs"]>;
    scope: PlantScope;
}) {
    const t = useTranslations("PriceStops");
    const settings = useTranslations("PlantWorkspace");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <>
            {fee !== null && (
                <p>{t("belowFee", { fee: format.recorded(fee) })}</p>
            )}
            {loss && (
                <p>
                    {t("loss", {
                        hours: loss.hours,
                        energy: format.summaryQuantity(loss.mwh, units),
                        loss: format.recorded(loss.tl),
                    })}
                </p>
            )}
            {alwaysRan && (
                <p>
                    {t("alwaysRan")}{" "}
                    <AppLink
                        href={routes.plant(
                            scope.tenant_id,
                            scope.region_id,
                            "settings",
                            { view: "sales" },
                        )}
                    >
                        {settings("sales")}
                    </AppLink>
                </p>
            )}
        </>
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
            {setting?.runs && (
                <RunsAtLowPrices runs={setting.runs} scope={scope} />
            )}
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
