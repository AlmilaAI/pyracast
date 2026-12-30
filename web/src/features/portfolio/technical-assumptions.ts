import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";

type Schemas = components["schemas"];

export function measurementPointKey(
    basis: Schemas["RegistrationPreviewOutput"]["measurement_basis"],
) {
    return basis === "ac_generation" ? "acGeneration" : "netExport";
}

export function useTechnicalAssumptions(
    preview: Schemas["RegistrationPreviewOutput"] | undefined,
): string[] {
    const t = useTranslations("PlantOnboarding");
    const layout = useTranslations("PlantLayout");
    const format = useFormat();
    const lines: string[] = [];
    const array = preview?.arrays[0];
    if (!array) return lines;
    if (array.mount === "dual_axis" && preview.dual_axis_max_tilt != null)
        lines.push(
            t("dualAxisTilt", {
                deg: format.recorded(preview.dual_axis_max_tilt),
            }),
        );
    if (array.mount === "single_axis") {
        if (array.gcr !== null)
            lines.push(
                t("trackerGcr", { percent: format.percent(array.gcr, 2) }),
            );
        if (array.axis_azimuth !== null)
            lines.push(
                array.axis_azimuth === 0 || array.axis_azimuth === 180
                    ? t("trackerAxisNorthSouth")
                    : t("trackerAxisFromNorth", {
                          deg: format.recorded(array.axis_azimuth),
                      }),
            );
        if (array.max_angle !== null)
            lines.push(
                `${layout("rotationLimit")}: ${format.recorded(array.max_angle)}°`,
            );
        if (array.backtrack !== null)
            lines.push(
                `${layout("shadeAvoidance")}: ${layout(array.backtrack ? "on" : "off")}`,
            );
    }
    if (array.gamma_pdc !== null)
        lines.push(
            t("heatLoss", {
                value: format.percent(Math.abs(array.gamma_pdc), 4),
            }),
        );
    if (array.thermal_class !== null)
        lines.push(
            `${t("airFlowLabel")}: ${t(`airFlow.${array.thermal_class}`)}`,
        );
    return lines;
}
