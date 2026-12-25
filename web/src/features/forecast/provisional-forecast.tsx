import { useTranslations } from "next-intl";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";

export function ProvisionalForecastNotice({
    recordDays,
    comingDay = false,
    needsLongerFile = false,
}: {
    recordDays: number | null | undefined;
    comingDay?: boolean;
    needsLongerFile?: boolean;
}) {
    const t = useTranslations("Forecast");
    const config = useTranslations("PlantConfiguration");
    const { tenantId, regionId } = useExportPlant();
    const { write } = useWorkspaceCapabilities();
    if (recordDays == null) return null;
    return (
        <div data-provisional-forecast>
            <Notice>
                {t("provisionalForecast", { days: recordDays })}
                {comingDay && ` ${t("forecastEmailLater")}`}
                {comingDay && needsLongerFile && write && (
                    <>
                        {" "}
                        {config("forecastNotice.longer_file")}{" "}
                        <AppLink
                            href={routes.productionImport(tenantId, regionId)}
                        >
                            {config("forecastNotice.upload_file")}
                        </AppLink>
                    </>
                )}
            </Notice>
        </div>
    );
}
