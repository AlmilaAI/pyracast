import type { components } from "@/lib/schema";

export type ForecastUnavailableReason = NonNullable<
    components["schemas"]["PlantParametersOutput"]["forecast_unavailable_reason"]
>;

type UnknownPowerField =
    "licensed" | "unlicensed" | "generic" | "agreement" | "inverter" | "both";

type ConfigNoticeSuffix =
    | ForecastUnavailableReason
    | "missing_inverter_capacity_readonly"
    | "unknown_export_limit_settings"
    | "unknown_export_limit_readonly";

const CFG = "PlantConfiguration" as const;
const ONB = "PlantOnboarding" as const;

export type ForecastNoticeResolution =
    | { namespace: typeof CFG; key: `forecastNotice.${ConfigNoticeSuffix}` }
    | {
          namespace: typeof ONB;
          key: "otherMountForecastNotice" | "zeroExportLimitForecastNotice";
      }
    | {
          namespace: typeof ONB;
          key: "unknownPowerNotice";
          pending: boolean;
          field: UnknownPowerField;
      };

export function resolveForecastNotice({
    reason,
    exportLimitMw: lim,
    measurementBasis,
    mount,
    canWrite: w,
    context,
    licenceKind: lk,
}: {
    reason: ForecastUnavailableReason | null;
    exportLimitMw?: number | null;
    measurementBasis:
        | components["schemas"]["PlantParametersOutput"]["measurement_basis"]
        | null;
    mount?: string | null;
    canWrite: boolean;
    context: "registration" | "settings";
    licenceKind?: "licensed" | "unlicensed" | "unlicensed_own_site" | null;
}): ForecastNoticeResolution | null {
    if (!reason) return null;
    const reg = context === "registration";
    const cfg = (s: ConfigNoticeSuffix): ForecastNoticeResolution => ({
        namespace: CFG,
        key: `forecastNotice.${s}`,
    });
    const unk = (field: UnknownPowerField): ForecastNoticeResolution => ({
        namespace: ONB,
        key: "unknownPowerNotice",
        pending: w,
        field,
    });
    if (reg && reason === "unsupported_mounting" && mount === "other")
        return { namespace: ONB, key: "otherMountForecastNotice" };
    if (reason === "missing_inverter_capacity")
        return reg && lk === "unlicensed_own_site"
            ? unk(!w ? "agreement" : lim === null ? "both" : "inverter")
            : cfg(w ? reason : "missing_inverter_capacity_readonly");
    if (reason === "unsupported_export_limit") {
        if (lim === null && measurementBasis === "net_export")
            return reg
                ? unk(
                      lk === "licensed"
                          ? "licensed"
                          : lk
                            ? "unlicensed"
                            : "generic",
                  )
                : cfg(
                      w
                          ? "unknown_export_limit_settings"
                          : "unknown_export_limit_readonly",
                  );
        if (reg && lim === 0)
            return { namespace: ONB, key: "zeroExportLimitForecastNotice" };
    }
    return cfg(reason);
}

export function formatForecastNotice(
    resolved: ForecastNoticeResolution | null,
    onboarding: (
        key: string,
        values?: { field?: string; pending?: string },
    ) => string,
    config: (key: string) => string,
    locale: string,
    inverterLabel?: string,
): string | null {
    if (!resolved) return null;
    if (resolved.namespace === CFG) return config(resolved.key);
    if (!("field" in resolved)) return onboarding(resolved.key);
    const low = (s: string) => s.toLocaleLowerCase(locale);
    const limit = onboarding("exportLimitLabel");
    const { field: f, pending } = resolved;
    const head =
        f === "generic"
            ? limit
            : onboarding(
                  f === "licensed"
                      ? "licensedPowerQuestion"
                      : "unlicensedPowerQuestion",
              );
    const inv = inverterLabel ? low(inverterLabel) : "";
    const detail =
        f === "generic" || f === "agreement"
            ? ""
            : f === "inverter"
              ? inv
              : `${f === "both" && inv ? `${inv}, ` : ""}${low(limit)}`;
    return onboarding(resolved.key, {
        field: `${locale === "tr" ? head : low(head)}${detail ? ` (${detail})` : ""}`,
        pending: pending ? "yes" : "no",
    });
}
