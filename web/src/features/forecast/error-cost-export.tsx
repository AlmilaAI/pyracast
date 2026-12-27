import { useLocale, useTranslations } from "next-intl";
import { useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { displayMessage } from "@/lib/api/errors";
import { exportStem } from "@/lib/identity";
import { downloadServerWorkbook } from "@/lib/server-export";
import { useExportPlant } from "@/ui/export-plant";

const exportPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/error-cost/export/";

export function ErrorCostExport({
    scope,
    month,
    unavailable,
}: {
    scope: PlantScope;
    month: string;
    unavailable: boolean;
}) {
    const t = useTranslations("ErrorCost");
    const language = useLocale();
    const plant = useExportPlant();
    const [state, setState] = useState<
        | { status: "idle" | "preparing" | "started" }
        | { status: "failed"; message: string }
    >({ status: "idle" });
    const error = state.status === "failed" ? state.message : undefined;
    const preparing = state.status === "preparing";
    const running = useRef(false);

    async function download() {
        if (running.current || unavailable) return;
        running.current = true;
        setState({ status: "preparing" });
        try {
            const url = apiUrl(exportPath, {
                path: scope,
                query: { month },
            });
            await downloadServerWorkbook(
                url,
                language,
                `${exportStem(plant)}-${month}-${t("file")}.xlsx`,
            );
            setState({ status: "started" });
        } catch (err) {
            setState({
                status: "failed",
                message: displayMessage(err, t("excel_failed")),
            });
        } finally {
            running.current = false;
        }
    }

    return (
        <>
            <button
                type="button"
                className="button secondary error-cost-export"
                onClick={() => void download()}
                aria-busy={preparing}
                aria-disabled={unavailable || preparing}
            >
                <span>{t("download_excel")}</span>
                {preparing && (
                    <span className="loading-indicator" aria-hidden="true" />
                )}
            </button>
            <p className="sr-only" role="status">
                {preparing && t("excel_preparing")}
                {state.status === "started" && t("excel_started")}
            </p>
            {error && (
                <p className="fine error-cost-export-error" role="alert">
                    {error}
                </p>
            )}
        </>
    );
}
