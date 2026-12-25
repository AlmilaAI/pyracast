"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { ApiError } from "@/lib/api/errors";
import { unscaleDecimal, type UnitScale } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { decimalValue } from "@/features/portfolio/decimal";
import { Field, formText } from "@/ui/form";
import type { DisplayUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import {
    nearestStationCount,
    stationCount,
    type CapacityRow,
} from "../workspace/capacity-rows";
import type { Ceilings } from "./outage-editor";
import { StationGrid, type StationOut } from "./station-grid";

export type StatedStations = components["schemas"]["StatedStationsInput"];

export function sizesRecorded(capacity: CapacityRow) {
    return (
        capacity.inverter_station_count !== null &&
        capacity.stations.filter((station) => station.ac_capacity_mw !== null)
            .length === capacity.inverter_station_count
    );
}

// Reads what the form asked about the plant because its record lacks the number of stations or total inverter power.
export function useStatedStations(scale: UnitScale) {
    const capacity = useTranslations("PlantCapacity");
    const configuration = useTranslations("PlantConfiguration");
    const refuse = (field: keyof StatedStations, message: string) =>
        new ApiError(message, { fields: { [field]: message } });
    return (data: FormData): StatedStations | undefined => {
        const askingCount = data.has("inverter_station_count");
        if (!askingCount && !data.has("inverter_capacity_mw")) return undefined;
        const power = decimalValue(formText(data, "inverter_capacity_mw"));
        if (power !== undefined && !(power > 0))
            throw refuse(
                "inverter_capacity_mw",
                configuration("invalidInverterCapacity"),
            );
        if (!askingCount && power === undefined) return undefined;
        const count = stationCount(
            formText(
                data,
                askingCount
                    ? "inverter_station_count"
                    : "recorded_station_count",
            ),
        );
        if (!count) {
            if (askingCount)
                throw refuse(
                    "inverter_station_count",
                    capacity("stationCountRange"),
                );
            return undefined;
        }
        return {
            inverter_station_count: count,
            inverter_capacity_mw:
                power === undefined ? null : unscaleDecimal(power, scale),
        };
    };
}

export function StationChoice({
    capacity,
    ceilings,
    units,
    chosen,
    hint,
    openSince,
    timezone,
    refuses = () => false,
    panelsOffered = false,
}: {
    capacity: CapacityRow;
    ceilings: Ceilings;
    units: DisplayUnits;
    chosen: readonly number[];
    hint: string;
    openSince: ReadonlyMap<number, string>;
    timezone: string;
    // Whether the entered period repeats an open record that began then.
    refuses?: (since: string) => boolean;
    panelsOffered?: boolean;
}) {
    const t = useTranslations("Outages");
    const onboarding = useTranslations("PlantOnboarding");
    const format = useFormat();
    const [typed, setTyped] = useState<string>();
    const known = nearestStationCount(ceilings.rows, capacity);
    const answer = typed ?? String(known?.inverter_station_count ?? "");
    const recorded = capacity.inverter_station_count;
    if (!recorded && !ceilings.direct)
        return (
            <Notice>
                {t("stationCountMissing")}
                {panelsOffered && ` ${t("reportPanelsInstead")}`}
            </Notice>
        );
    const needsInverterPower =
        ceilings.direct &&
        capacity.inverter_capacity_mw === null &&
        !sizesRecorded(capacity);
    const inverterPowerField = needsInverterPower && (
        <Field
            label={t("inverterTotalAsked", {
                unit: units.ac_power,
            })}
            name="inverter_capacity_mw"
            inputMode="decimal"
            hint={onboarding("inverterCapacityHint")}
        />
    );
    const count = recorded ?? stationCount(answer) ?? 0;
    const out = new Map(
        [...openSince].map(([number, since]): [number, StationOut] => [
            number,
            {
                day: format.date(since, timezone),
                refused: refuses(since) && !chosen.includes(number),
            },
        ]),
    );
    return (
        <>
            {!recorded ? (
                <div className={needsInverterPower ? "form-grid" : undefined}>
                    <Field
                        label={t("stationCountAsked")}
                        name="inverter_station_count"
                        inputMode="numeric"
                        value={answer}
                        hint={
                            known &&
                            t("stationCountFrom", {
                                day: format.longDay(known.first_day),
                            })
                        }
                        onChange={(event) =>
                            setTyped(event.currentTarget.value)
                        }
                        required
                    />
                    {inverterPowerField}
                </div>
            ) : (
                needsInverterPower && (
                    <>
                        <input
                            type="hidden"
                            name="recorded_station_count"
                            value={recorded}
                        />
                        {inverterPowerField}
                    </>
                )
            )}
            {count > 0 && (
                <StationGrid
                    name="stations_out"
                    legend={t("stationsLegend")}
                    hint={hint}
                    numbers={Array.from(
                        { length: count },
                        (_, index) => index + 1,
                    )}
                    chosen={chosen}
                    out={out}
                />
            )}
        </>
    );
}
