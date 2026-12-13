import { createTranslator } from "next-intl";
import type { CsvColumn, CsvTexts, CsvUnits } from "../../src/lib/csv";
import { importWords } from "../../src/lib/production";
import type { Language } from "../../src/i18n/language";
import { messages } from "../../src/i18n/messages";

const DEFAULT_UNITS: CsvUnits = {
    energy: "MWh",
    power: "MW",
    dc_power: "MWp",
    ac_power: "MW AC",
};
const ENERGY_COLS = new Set<CsvColumn>([
    "forecast_mwh",
    "model_forecast_mwh",
    "without_outage_mwh",
    "with_outage_mwh",
    "without_full_outage_mwh",
    "with_full_outage_mwh",
]);
const POWER_COLS = new Set<CsvColumn>([
    "power_mw",
    "power_without_outage_mw",
    "power_with_outage_mw",
    "power_without_full_outage_mw",
    "power_with_full_outage_mw",
    "export_limit_mw",
]);
const DC_COLS = new Set<CsvColumn>([
    "panels_in_service_mw",
    "panel_capacity_mwp",
]);
const AC_COLS = new Set<CsvColumn>(["inverter_capacity_mw"]);

export function csvTexts(locale: Language = "en") {
    return [
        createTranslator({ locale, messages: messages[locale].ProductionCsv }),
        importWords([messages.en, messages.tr]),
    ] as const;
}

export function fileTexts(locale: Language = "en"): CsvTexts {
    const catalogue = messages[locale];
    const file = createTranslator({ locale, messages: catalogue.CsvFile });
    const labels = createTranslator({ locale, messages: catalogue.Enums });
    return {
        column: (column, units = DEFAULT_UNITS) => {
            const unit = ENERGY_COLS.has(column)
                ? units.energy
                : POWER_COLS.has(column)
                  ? units.power
                  : DC_COLS.has(column)
                    ? units.dc_power
                    : AC_COLS.has(column)
                      ? units.ac_power
                      : null;
            return unit
                ? file(`columns.${column}`, { unit })
                : file(`columns.${column}`);
        },
        text: (text) =>
            text.kind === "word"
                ? file(`words.${text.word}`)
                : labels(`${text.group}.${text.value}` as never),
    };
}
