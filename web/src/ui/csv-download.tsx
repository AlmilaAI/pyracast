"use client";

import { useTranslations } from "next-intl";
import {
    csvDocument,
    readable,
    type CsvColumn,
    type CsvExport,
    type CsvTexts,
    type CsvUnits,
} from "@/lib/csv";
import { useLabel } from "./vocabulary";
import { useWorkspaceCapabilities } from "./workspace-access";

const DEFAULT_CSV_UNITS: CsvUnits = {
    energy: "MWh",
    power: "MW",
    dc_power: "MWp",
    ac_power: "MW AC",
};

const ENERGY_COLUMNS = new Set<CsvColumn>([
    "forecast_mwh",
    "model_forecast_mwh",
    "without_outage_mwh",
    "with_outage_mwh",
    "without_full_outage_mwh",
    "with_full_outage_mwh",
]);
const POWER_COLUMNS = new Set<CsvColumn>([
    "power_mw",
    "power_without_outage_mw",
    "power_with_outage_mw",
    "power_without_full_outage_mw",
    "power_with_full_outage_mw",
    "export_limit_mw",
    "power_limit_mw",
]);
const DC_POWER_COLUMNS = new Set<CsvColumn>([
    "panels_in_service_mw",
    "panel_capacity_mwp",
]);
const AC_POWER_COLUMNS = new Set<CsvColumn>(["inverter_capacity_mw"]);

function columnUnit(column: CsvColumn, units: CsvUnits): string | null {
    if (ENERGY_COLUMNS.has(column)) return units.energy;
    if (POWER_COLUMNS.has(column)) return units.power;
    if (DC_POWER_COLUMNS.has(column)) return units.dc_power;
    if (AC_POWER_COLUMNS.has(column)) return units.ac_power;
    return null;
}

function useCsvTexts(): CsvTexts {
    const t = useTranslations("CsvFile");
    const label = useLabel();
    return {
        column: (column, units = DEFAULT_CSV_UNITS) => {
            const unit = columnUnit(column, units);
            return unit
                ? t(`columns.${column}`, { unit })
                : t(`columns.${column}`);
        },
        text: (text) =>
            text.kind === "word"
                ? t(`words.${text.word}`)
                : label(text.group, text.value),
    };
}

export function CsvDownload({
    build,
    label,
    pending = false,
}: {
    build: () => CsvExport;
    label?: string;
    pending?: boolean;
}) {
    const t = useTranslations("CsvDownload");
    const common = useTranslations("Common");
    const texts = useCsvTexts();
    if (!useWorkspaceCapabilities().download) return null;
    return (
        <button
            type="button"
            className="button secondary"
            disabled={pending}
            onClick={() => {
                const file = build();
                const { header, rows } = readable(file, texts);
                const url = URL.createObjectURL(
                    new Blob([csvDocument(header, rows)], {
                        type: "text/csv;charset=utf-8",
                    }),
                );
                const link = document.createElement("a");
                link.href = url;
                link.download = file.filename;
                document.body.append(link);
                link.click();
                link.remove();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
            }}
        >
            {pending ? common("working") : (label ?? t("download_csv"))}
        </button>
    );
}
