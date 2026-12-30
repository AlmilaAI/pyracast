"use client";

import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import {
    columnUnit,
    factUnit,
    readable,
    type ExportFile,
    type ExportTexts,
} from "@/lib/export-file";
import { saveFile } from "@/lib/save-file";
import { useLabel } from "./vocabulary";

function useExportTexts(): ExportTexts {
    const t = useTranslations("ExportFile");
    const label = useLabel();
    const column: ExportTexts["column"] = (name, units) => {
        const unit = columnUnit(name, units);
        return unit ? t(`columns.${name}`, { unit }) : t(`columns.${name}`);
    };
    return {
        language: useLocale() === "tr" ? "tr" : "en",
        sheet: (name) => t(`sheets.${name}`),
        column,
        fact: (name, units) => {
            const unit = factUnit(name, units);
            return unit ? t(`facts.${name}`, { unit }) : t(`facts.${name}`);
        },
        text: (text, units) =>
            text.kind === "word"
                ? t(`words.${text.word}`)
                : text.kind === "column"
                  ? column(text.column, units)
                  : label(text.group, text.value),
    };
}

export function ExportDownload({
    build,
    label,
    pending = false,
    disabled = false,
}: {
    build: () => ExportFile | Promise<ExportFile>;
    label?: string;
    pending?: boolean;
    disabled?: boolean;
}) {
    const t = useTranslations("ExportDownload");
    const common = useTranslations("Common");
    const texts = useExportTexts();
    const [state, setState] = useState<"idle" | "preparing" | "failed">("idle");

    async function download() {
        if (disabled || pending) return;
        setState("preparing");
        try {
            const file = await build();
            const sheet = readable(file, texts);
            const { workbookBlob } = await import("@/lib/workbook");
            saveFile(await workbookBlob(sheet), file.filename);
            setState("idle");
        } catch {
            setState("failed");
        }
    }

    return (
        <>
            <button
                type="button"
                className="button secondary"
                disabled={disabled || pending || state === "preparing"}
                onClick={() => void download()}
            >
                {label ?? (pending ? common("working") : t("download"))}
            </button>
            {state === "failed" && <p role="alert">{t("failed")}</p>}
        </>
    );
}
