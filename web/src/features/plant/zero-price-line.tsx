"use client";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { STOP_HOURS_FRAGMENT } from "@/lib/outages";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { AppLink } from "@/ui/app-link";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";

export function ZeroPriceLine({
    zeroPrice,
    scope,
    timezone,
}: {
    zeroPrice: components["schemas"]["ZeroPriceHoursOutput"];
    scope: PlantScope;
    timezone: string;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const { manage, propose } = useWorkspaceCapabilities();
    if (!manage && !propose) return null;
    const hours = zeroPrice.periods
        .map(({ starts_at, ends_at }) =>
            [starts_at, ends_at]
                .map((at) => format.clock(at, timezone))
                .join("\u2013"),
        )
        .join(", ");
    return (
        <Notice>
            {t("zeroPriceTomorrow", {
                hours,
                energy: format.summaryQuantity(zeroPrice.energy_mwh, units),
            })}{" "}
            <AppLink
                href={`${routes.plant(scope.tenant_id, scope.region_id, "outages")}${STOP_HOURS_FRAGMENT}`}
            >
                {t("enterStopHours")}
            </AppLink>
        </Notice>
    );
}
