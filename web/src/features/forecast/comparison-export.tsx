import { useLocale, useTranslations } from "next-intl";
import { useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { displayMessage } from "@/lib/api/errors";
import { exportStem } from "@/lib/identity";
import { downloadServerWorkbook } from "@/lib/server-export";
import type { components } from "@/lib/schema";
import { useExportPlant } from "@/ui/export-plant";

const exportPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/export/";

export function ComparisonExport({
    scope,
    data,
    unavailable,
}: {
    scope: PlantScope;
    data: components["schemas"]["PerformanceOutput"];
    unavailable: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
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
                query: {
                    start_date: data.start_date,
                    end_date: data.end_date,
                    gate: data.gate ?? undefined,
                },
            });
            const choice = { sale: "-gop", plan: "", intraday: "-gip" }[
                data.gate ?? "plan"
            ];
            await downloadServerWorkbook(
                url,
                language,
                `${exportStem(plant)}-${data.start_date}-${data.end_date}-${t("file")}${choice}.xlsx`,
            );
            setState({ status: "started" });
        } catch (error) {
            setState({
                status: "failed",
                message: displayMessage(error, t("excel_failed")),
            });
        } finally {
            running.current = false;
        }
    }

    return (
        <>
            <button
                type="button"
                className="button secondary comparison-export"
                onClick={() => void download()}
                aria-busy={preparing}
                aria-disabled={unavailable || preparing}
            >
                <span className="comparison-export-label">
                    {t("download_excel")}
                </span>
                {preparing && (
                    <span className="loading-indicator" aria-hidden="true" />
                )}
            </button>
            <p className="sr-only" role="status">
                {preparing && t("excel_preparing")}
                {state.status === "started" && t("excel_started")}
            </p>
            <p
                className="fine comparison-error comparison-export-error"
                role="alert"
            >
                {error}
            </p>
        </>
    );
}
