"use client";
import { useTranslations } from "next-intl";
import { Notice } from "@/ui/ui";
import type { CapacityRow } from "../workspace/capacity-rows";
import { StationGrid } from "./station-grid";

export function StationChoice({
    capacity,
    chosen,
    hint,
    capacityHref,
}: {
    capacity: CapacityRow;
    chosen: readonly number[];
    hint: string;
    capacityHref: string | null;
}) {
    const t = useTranslations("Outages");
    const count = capacity.inverter_station_count;
    if (!count)
        return (
            <Notice>
                {capacityHref ? (
                    <a href={capacityHref}>{t("stationCountMissing")}</a>
                ) : (
                    t("stationCountMissingViewer")
                )}
            </Notice>
        );
    return (
        <StationGrid
            name="stations_out"
            legend={t("stationsLegend")}
            hint={hint}
            numbers={Array.from({ length: count }, (_, index) => index + 1)}
            chosen={chosen}
        />
    );
}
