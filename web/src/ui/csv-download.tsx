"use client";

import { useTranslations } from "next-intl";
import {
    csvDocument,
    readable,
    type CsvExport,
    type CsvTexts,
} from "@/lib/csv";
import { useLabel } from "./vocabulary";
import { useWorkspaceCapabilities } from "./workspace-access";

function useCsvTexts(): CsvTexts {
    const t = useTranslations("CsvFile");
    const label = useLabel();
    return {
        column: (column) => t(`columns.${column}`),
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
