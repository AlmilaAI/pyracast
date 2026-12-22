import { createTranslator } from "next-intl";
import { columnUnit, type ExportTexts } from "../../src/lib/export-file";
import type { Language } from "../../src/i18n/language";
import { messages } from "../../src/i18n/messages";

export function fileTexts(locale: Language = "en"): ExportTexts {
    const catalogue = messages[locale];
    const file = createTranslator({ locale, messages: catalogue.ExportFile });
    const labels = createTranslator({ locale, messages: catalogue.Enums });
    return {
        column: (column, units) => {
            const unit = columnUnit(column, units);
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
