"use client";

import { useTranslations } from "next-intl";
import { useState } from "react";
import {
    columnUnit,
    readable,
    type ExportFile,
    type ExportTexts,
} from "@/lib/export-file";
import { saveFile } from "@/lib/save-file";
import { useLabel } from "./vocabulary";

function useExportTexts(): ExportTexts {
    const t = useTranslations("ExportFile");
    const label = useLabel();
    return {
        column: (column, units) => {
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
