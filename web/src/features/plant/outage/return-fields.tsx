"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { ApiError, DisplayError } from "@/lib/api/errors";
import { unscaleDecimal, type UnitScale } from "@/lib/format/number";
import { isAhead } from "@/lib/outage-days";
import { decimalValue } from "@/features/portfolio/decimal";
import { Field, formText } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import type { Outage, OutageChange } from "./model";
import {
    pastInstant,
    PastTimeField,
    startOfCurrentMinute,
    type Translate,
} from "./outage-time";
import { StationGrid } from "./station-grid";

type ReturnTranslate = ReturnType<typeof useTranslations<"OpenLosses">>;

export function partialReturn(
    data: FormData,
    outage: Outage,
    timezone: string,
    scale: UnitScale,
    t: ReturnTranslate,
    outages: Translate,
): Extract<OutageChange, { action: "resolve" }> {
    const ends_at = pastInstant(data, timezone, outages);
    if (!ends_at) throw new DisplayError(outages("chooseEndTime"));
    if (Date.parse(ends_at) <= Date.parse(outage.starts_at))
        throw new DisplayError(outages("resolutionAfterStart"));
    const change = { action: "resolve", outage, ends_at } as const;
    const panels = decimalValue(formText(data, "available_dc_mw").trim());
    if (panels !== undefined) {
        if (!Number.isFinite(panels))
            throw new ApiError(t("panelsNotANumber"), {
                fields: { available_dc_mw: t("panelsNotANumber") },
            });
        return { ...change, available_dc_mw: unscaleDecimal(panels, scale) };
    }
    if (!data.has("stations_offered")) return change;
    const stations_back = data.getAll("stations_back").map(Number);
    if (!stations_back.length)
        throw new ApiError(t("chooseStationsBack"), {
            fields: { stations_back: t("chooseStationsBack") },
        });
    return stations_back.length === outage.stations_out.length
        ? change
        : { ...change, stations_back };
}

export function PartialReturnFields({
    outage,
    direct,
    timezone,
    suggestedAt,
}: {
    outage: Outage;
    direct: boolean;
    timezone: string;
    suggestedAt?: string | null;
}) {
    const t = useTranslations("OpenLosses");
    const units = usePlantUnits();
    const [{ filledFrom, stations }] = useState(() => ({
        filledFrom:
            suggestedAt &&
            !isAhead(suggestedAt) &&
            Date.parse(suggestedAt) > Date.parse(outage.starts_at)
                ? suggestedAt
                : startOfCurrentMinute(),
        stations: outage.stations_out,
    }));
    // Another person may change the record's stations meanwhile: the ticks stay, and only stations seen
    // at the opening start ticked.
    const several = Math.max(stations.length, outage.stations_out.length) > 1;
    return (
        <>
            {several && direct && (
                <>
                    <input type="hidden" name="stations_offered" value="yes" />
                    <StationGrid
                        name="stations_back"
                        legend={t("stationsBack")}
                        hint={t("stationsBackHelp")}
                        numbers={outage.stations_out}
                        chosen={stations}
                    />
                </>
            )}
            {several && !direct && <p>{t("allStationsBack")}</p>}
            <PastTimeField
                label={t(
                    outage.effect === "grid_limit"
                        ? "limitLiftedAt"
                        : "backInServiceAt",
                )}
                timezone={timezone}
                filledFrom={filledFrom}
                after={outage.starts_at}
            />
            {outage.effect === "reduced_capacity" && direct && (
                <Field
                    name="available_dc_mw"
                    label={t("panelsNow", { unit: units.dc_power })}
                    hint={t("panelsNowHelp")}
                    inputMode="decimal"
                />
            )}
        </>
    );
}
