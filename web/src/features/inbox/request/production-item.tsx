"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import {
    intervalKey,
    qualityOf,
    type Bounds,
    type RevertInterval,
} from "@/lib/production";
import type { components } from "@/lib/schema";
import type { DisplayUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";

export type ProductionItem = components["schemas"]["ProductionItemOutput"];
export type Reading = Pick<
    components["schemas"]["ProductionValueOutput"],
    "energy_mwh" | "quality" | "source_kind"
>;

export function restoredReading(interval: RevertInterval): Reading {
    return {
        energy_mwh: interval.energy_mwh,
        quality: interval.quality,
        source_kind:
            interval.source_kind === "earlier_entered"
                ? "manual"
                : "settlement_injection",
    };
}

// The intervals a revert restores, unless it restores exactly the reverted one.
export function restoredIntervals(row: ProductionItem): RevertInterval[] {
    return requestedReading(row) ? [] : (row.revert_effective?.intervals ?? []);
}

export function requestedReading(row: ProductionItem): Reading | null {
    if (row.action === "set" || !row.revert_effective) return row.proposed;
    const [restored, ...others] = row.revert_effective.intervals;
    return restored &&
        !others.length &&
        Date.parse(restored.starts_at) === Date.parse(row.starts_at) &&
        Date.parse(restored.ends_at) === Date.parse(row.ends_at)
        ? restoredReading(restored)
        : null;
}

export function currentChanged(row: ProductionItem): boolean {
    return (
        row.baseline_energy_mwh !== (row.current?.energy_mwh ?? null) ||
        row.baseline_source_kind !== (row.current?.source_kind ?? "")
    );
}

export function exceedsCapacity(row: ProductionItem): boolean {
    return (row.warnings ?? []).some(
        (warning) => warning.code === "energy_exceeds_capacity",
    );
}

export function shownIntervals(row: ProductionItem): Bounds[] {
    return [
        row,
        ...(row.provider_intervals ?? []),
        ...(row.revert_effective?.intervals ?? []),
    ];
}

export function useIntervalLabel(timezone: string, shown: readonly Bounds[]) {
    const time = useFormat().intervals(
        timezone,
        shown.map((bounds) => [bounds.starts_at, bounds.ends_at] as const),
    );
    return (bounds: Bounds) =>
        `${time(bounds.starts_at)}–${time(bounds.ends_at)}`;
}

export function useReadingText(units: DisplayUnits) {
    const t = useTranslations("ChangeRequests");
    const words = useTranslations("ExportFile.words");
    const format = useFormat();
    const label = useLabel();
    return {
        quality: ({ quality }: Reading) =>
            quality === "mixed"
                ? words("mixed")
                : label("ObservationQuality", qualityOf(quality)),
        source: ({ source_kind }: Reading) =>
            t(source_kind === "manual" ? "manual" : "provider"),
        atSubmission: ({ baseline_energy_mwh: energy }: ProductionItem) =>
            `${t("atSubmission")}: ${energy === null ? t("noReading") : format.hourlyQuantity(energy, units)}`,
    };
}

export function CurrentChangedNotice({
    rows,
}: {
    rows: readonly ProductionItem[];
}) {
    const t = useTranslations("ChangeRequests");
    return rows.some(currentChanged) && <Notice>{t("currentChanged")}</Notice>;
}

export function CapacityNotice({ row }: { row: ProductionItem }) {
    const t = useTranslations("ChangeRequests");
    return (
        exceedsCapacity(row) && (
            <Notice warning>{t("energyExceedsCapacity")}</Notice>
        )
    );
}

export function AutomaticIntervals({
    intervals,
    units,
    intervalLabel,
}: {
    intervals: ProductionItem["provider_intervals"];
    units: DisplayUnits;
    intervalLabel: (bounds: Bounds) => string;
}) {
    const t = useTranslations("ChangeRequests");
    const format = useFormat();
    return (
        <details>
            <summary>{t("automaticIntervals")}</summary>
            <ul>
                {intervals.map((interval) => (
                    <li key={intervalKey(interval)}>
                        {intervalLabel(interval)}:{" "}
                        {format.hourlyQuantity(interval.energy_mwh, units)}
                    </li>
                ))}
            </ul>
        </details>
    );
}
