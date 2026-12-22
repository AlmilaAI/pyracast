"use client";

import { useTranslations } from "next-intl";
import { useState } from "react";
import {
    columnUnit,
    readable,
    type ExportFile,
    type ExportTexts,
} from "@/lib/export-file";
import { useLabel } from "./vocabulary";
import { useWorkspaceCapabilities } from "./workspace-access";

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

export function saveFile(blob: Blob, filename: string) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function ExportDownload({
    build,
    label,
    pending = false,
}: {
    build: () => ExportFile;
    label?: string;
    pending?: boolean;
}) {
    const t = useTranslations("ExportDownload");
    const common = useTranslations("Common");
    const texts = useExportTexts();
    const [state, setState] = useState<"idle" | "preparing" | "failed">("idle");
    if (!useWorkspaceCapabilities().download) return null;

    async function download() {
        setState("preparing");
        try {
            const file = build();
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
                disabled={pending || state === "preparing"}
                onClick={() => void download()}
            >
                {pending ? common("working") : (label ?? t("download"))}
            </button>
            {state === "failed" && <p role="alert">{t("failed")}</p>}
        </>
    );
}
