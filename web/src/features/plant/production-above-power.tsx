import { useLocale, useTranslations } from "next-intl";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import {
    formatForecastReason,
    saysTooHigh,
    type ForecastReason,
} from "./forecast-notice";

export function ProductionAbovePower({
    reasons,
    surface,
}: {
    reasons: readonly ForecastReason[] | undefined;
    surface: "settings" | "forecast";
}) {
    const config = useTranslations("PlantConfiguration");
    const onboarding = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const canWrite = useWorkspaceCapabilities().write;
    const { tenantId, regionId } = useExportPlant();
    const reason = reasons?.find(saysTooHigh);
    if (!reason) return null;
    const ofOutage = reason.code === "production_above_outage";
    return (
        <Notice warning>
            {formatForecastReason(config, onboarding, reason, {
                surface,
                locale,
                canWrite,
            })}
            {(surface === "forecast" || ofOutage) && canWrite && (
                <>
                    {" "}
                    <AppLink
                        href={
                            ofOutage
                                ? routes.plant(tenantId, regionId, "outages")
                                : routes.plant(tenantId, regionId, "settings", {
                                      view: "configuration",
                                  })
                        }
                    >
                        {config(
                            `forecastNotice.${ofOutage ? "open_outages" : "open_details"}`,
                        )}
                    </AppLink>
                </>
            )}
        </Notice>
    );
}
