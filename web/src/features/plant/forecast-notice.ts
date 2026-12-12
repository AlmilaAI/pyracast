import type { components } from "@/lib/schema";

export type ForecastUnavailableReason = NonNullable<
    components["schemas"]["PlantParametersOutput"]["forecast_unavailable_reason"]
>;

export type ForecastNoticeResolution =
    | {
          namespace: "PlantConfiguration";
          key:
              | `forecastNotice.${ForecastUnavailableReason}`
              | "forecastNotice.missing_inverter_capacity_readonly";
      }
    | {
          namespace: "PlantOnboarding";
          key:
              | "otherMountForecastNotice"
              | "unknownExportLimitForecastNotice"
              | "zeroExportLimitForecastNotice";
      };

export function resolveForecastNotice({
    reason,
    exportLimitMw,
    mount,
    canWrite,
    context,
}: {
    reason: ForecastUnavailableReason | null;
    exportLimitMw?: number | null;
    mount?: string | null;
    canWrite: boolean;
    context: "registration" | "settings";
}): ForecastNoticeResolution | null {
    if (reason === null) return null;
    if (
        reason === "unsupported_mounting" &&
        mount === "other" &&
        context === "registration"
    ) {
        return {
            namespace: "PlantOnboarding",
            key: "otherMountForecastNotice",
        };
    }
    if (reason === "missing_inverter_capacity") {
        return {
            namespace: "PlantConfiguration",
            key: canWrite
                ? "forecastNotice.missing_inverter_capacity"
                : "forecastNotice.missing_inverter_capacity_readonly",
        };
    }
    if (reason === "unsupported_export_limit") {
        if (exportLimitMw === null) {
            return {
                namespace: "PlantOnboarding",
                key: "unknownExportLimitForecastNotice",
            };
        }
        if (exportLimitMw === 0 && context === "registration") {
            return {
                namespace: "PlantOnboarding",
                key: "zeroExportLimitForecastNotice",
            };
        }
    }
    return {
        namespace: "PlantConfiguration",
        key: `forecastNotice.${reason}`,
    };
}
