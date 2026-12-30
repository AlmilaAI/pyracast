import { createTranslator } from "next-intl";
import {
    columnUnit,
    factUnit,
    type ExportTexts,
} from "../../src/lib/export-file";
import type { Language } from "../../src/i18n/language";
import { messages } from "../../src/i18n/messages";

export function fileTexts(locale: Language = "en"): ExportTexts {
    const catalogue = messages[locale];
    const file = createTranslator({ locale, messages: catalogue.ExportFile });
    const labels = createTranslator({ locale, messages: catalogue.Enums });
    const column: ExportTexts["column"] = (name, units) => {
        const unit = columnUnit(name, units);
        return unit
            ? file(`columns.${name}`, { unit })
            : file(`columns.${name}`);
    };
    return {
        language: locale,
        sheet: (name) => file(`sheets.${name}`),
        column,
        fact: (name, units) => {
            const unit = factUnit(name, units);
            return unit
                ? file(`facts.${name}`, { unit })
                : file(`facts.${name}`);
        },
        text: (text, units) =>
            text.kind === "word"
                ? file(`words.${text.word}`)
                : text.kind === "column"
                  ? column(text.column, units)
                  : labels(`${text.group}.${text.value}` as never),
    };
}
