import { useLocale, useTranslations } from "next-intl";
import { Fragment } from "react";
import {
    firmActionsFor,
    formatForecastReason,
    reasonsToShow,
    sufficientFileRequest,
    takesFile,
    type ForecastReason,
} from "./forecast-notice";
import { ForecastNoticeLine } from "./forecast-notice-line";
import { UnlicensedMeteringChecklist } from "./unlicensed-metering-checklist";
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
    const { tenantId, regionId, unlicensed } = useExportPlant();
    const fileRequest = sufficientFileRequest(reasons, canWrite);
    const dated = reasons.some((reason) => reason.first_day);
    const detailsPage = routes.plant(tenantId, regionId, "settings", {
        view: "configuration",
    });
    const codePage = `${detailsPage}#plant-code`;
    const outagesPage = routes.plant(tenantId, regionId, "outages");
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
                <>
                    <p className="fine">
                        {config("forecastNotice.production_file_length")}
                    </p>
                    {!reason.after_approval && unlicensed && (
                        <UnlicensedMeteringChecklist />
                    )}
                </>
            )}
            {reason.code === "no_production_data" &&
                !dated &&
                !takesFile(reason) && (
                    <p className="fine">{onboarding("reviewFooter")}</p>
                )}
            {canWrite &&
                firmActionsFor(reason).map((action) => (
                    <p key={action}>
                        <AppLink
                            href={
                                action === "upload_file"
                                    ? filePage
                                    : action === "open_outages"
                                      ? outagesPage
                                      : action === "add_code" ||
                                          action === "confirm_code" ||
                                          action === "check_code"
                                        ? codePage
                                        : detailsPage
                            }
                        >
                            {config(`forecastNotice.${action}`)}
                        </AppLink>
                    </p>
                ))}
        </Fragment>
    ));
}
