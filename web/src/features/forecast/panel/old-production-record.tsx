"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { plantDay } from "@/lib/format/time";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";

export function OldProductionRecordNotice({ day }: { day: string }) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const { write } = useWorkspaceCapabilities();
    return (
        <div data-old-production-record>
            <Notice warning>
                {t("oldProductionRecord", {
                    day: format.shortDay(day, plantDay(plant.timezone), "long"),
                })}
                {write && (
                    <>
                        {" "}
                        {t("oldProductionRecordAdvice")}{" "}
                        <AppLink
                            href={routes.productionImport(
                                plant.tenantId,
                                plant.regionId,
                            )}
                        >
                            {t("latestUsableProductionImport")}
                        </AppLink>
                    </>
                )}
            </Notice>
        </div>
    );
}
