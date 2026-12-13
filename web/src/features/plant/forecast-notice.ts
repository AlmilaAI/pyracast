import type { components } from "@/lib/schema";

export type ForecastUnavailableReason = NonNullable<
    components["schemas"]["PlantParametersOutput"]["forecast_unavailable_reason"]
>;

type UnknownExportLimitVariant = "licensed" | "unlicensed" | "generic";

export type ForecastNoticeResolution =
    | {
          namespace: "PlantConfiguration";
          key:
              | `forecastNotice.${ForecastUnavailableReason}`
              | "forecastNotice.missing_inverter_capacity_readonly";
      }
    | {
          namespace: "PlantOnboarding";
          key: "otherMountForecastNotice" | "zeroExportLimitForecastNotice";
      }
    | {
          namespace: "PlantOnboarding";
          key: "unknownExportLimitNotice" | "unknownExportLimitPendingNotice";
          field: UnknownExportLimitVariant;
      };

export function resolveForecastNotice({
    reason,
    exportLimitMw,
    mount,
    canWrite,
    context,
    licenceKind,
}: {
    reason: ForecastUnavailableReason | null;
    exportLimitMw?: number | null;
    mount?: string | null;
    canWrite: boolean;
    context: "registration" | "settings";
    licenceKind?: "licensed" | "unlicensed" | null;
}): ForecastNoticeResolution | null {
    if (reason === null) return null;
    const onb = (
        key: "otherMountForecastNotice" | "zeroExportLimitForecastNotice",
    ): ForecastNoticeResolution => ({ namespace: "PlantOnboarding", key });
    const cfg = (
        key:
            | `forecastNotice.${ForecastUnavailableReason}`
            | "forecastNotice.missing_inverter_capacity_readonly",
    ): ForecastNoticeResolution => ({ namespace: "PlantConfiguration", key });
    if (
        reason === "unsupported_mounting" &&
        mount === "other" &&
        context === "registration"
    )
        return onb("otherMountForecastNotice");
    if (reason === "missing_inverter_capacity")
        return cfg(
            canWrite
                ? "forecastNotice.missing_inverter_capacity"
                : "forecastNotice.missing_inverter_capacity_readonly",
        );
    if (reason === "unsupported_export_limit") {
        if (exportLimitMw === null)
            return {
                namespace: "PlantOnboarding",
                key: canWrite
                    ? "unknownExportLimitPendingNotice"
                    : "unknownExportLimitNotice",
                field: licenceKind ?? "generic",
            };
        if (exportLimitMw === 0 && context === "registration")
            return onb("zeroExportLimitForecastNotice");
    }
    return cfg(`forecastNotice.${reason}`);
}

export function formatForecastNotice(
    resolved: ForecastNoticeResolution | null,
    onboarding: (key: string, values?: { field: string }) => string,
    config: (key: string) => string,
    locale: string,
): string | null {
    if (!resolved) return null;
    if (resolved.namespace === "PlantConfiguration")
        return config(resolved.key);
    if (!("field" in resolved)) return onboarding(resolved.key);
    const tr = locale === "tr";
    const limit = onboarding("exportLimitLabel");
    const low = (text: string) => text.toLocaleLowerCase(locale);
    const question =
        resolved.field === "generic"
            ? null
            : onboarding(
                  resolved.field === "licensed"
                      ? "licensedPowerQuestion"
                      : "unlicensedPowerQuestion",
              );
    return onboarding(resolved.key, {
        field: question
            ? `${tr ? question : low(question)} (${low(limit)})`
            : tr
              ? limit
              : low(limit),
    });
}
