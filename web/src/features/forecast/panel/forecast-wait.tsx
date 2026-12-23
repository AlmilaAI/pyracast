import { useLocale, useTranslations } from "next-intl";
import { Fragment } from "react";
import {
    asksForFile,
    formatForecastReason,
    productionActionsFor,
    reasonsToShow,
    sufficientFileRequest,
    type ForecastReason,
} from "@/features/plant/forecast-notice";
import { ForecastNoticeLine } from "@/features/plant/forecast-notice-line";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";

export function ForecastWait({
    reasons,
}: {
    reasons: readonly ForecastReason[];
}) {
    const config = useTranslations("PlantConfiguration");
    const onboarding = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const canWrite = useWorkspaceCapabilities().write;
    const { tenantId, regionId } = useExportPlant();
    const fileRequest = sufficientFileRequest(reasons, canWrite);
    const dated = reasons.some((reason) => reason.first_day);
    const codePage = routes.plant(tenantId, regionId, "settings", {
        view: "configuration",
    });
    const filePage = `${routes.plant(tenantId, regionId, "production")}#production-import`;
    return reasonsToShow(reasons).map((reason) => (
        <Fragment key={reason.code}>
            <ForecastNoticeLine
                reason={reason}
                text={formatForecastReason(config, onboarding, reason, {
                    locale,
                    canWrite,
                    surface: "forecast",
                })}
            />
            {reason === fileRequest && (
                <p className="fine">
                    {config("forecastNotice.production_file_length")}
                </p>
            )}
            {reason.code === "no_production_data" &&
                !dated &&
                !asksForFile(reason) && (
                    <p className="fine">{onboarding("reviewFooter")}</p>
                )}
            {canWrite &&
                productionActionsFor(reason).map((action) => (
                    <p key={action}>
                        <AppLink
                            href={
                                action === "upload_file" ? filePage : codePage
                            }
                        >
                            {config(`forecastNotice.${action}`)}
                        </AppLink>
                    </p>
                ))}
        </Fragment>
    ));
}
