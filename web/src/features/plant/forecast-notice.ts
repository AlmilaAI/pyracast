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

type RefusalRow = components["schemas"]["CapacityRowOutput"];
type MeasurementBasis =
    components["schemas"]["PlantParametersOutput"]["measurement_basis"];

export function pendingRefusalReasons(
    primary: ForecastUnavailableReason | null,
    row: RefusalRow | undefined,
    basis: MeasurementBasis | undefined,
): ForecastUnavailableReason[] {
    if (primary === null) return [];
    const list: ForecastUnavailableReason[] = [primary];
    const add = (item: ForecastUnavailableReason) => {
        if (!list.includes(item)) list.push(item);
    };
    if (!row || !basis) return list;
    if (
        row.arrays.some(
            (a) =>
                a.mount === "fixed" &&
                (a.azimuth === null || a.field_sources.azimuth === "assumed"),
        )
    )
        add("undeclared_array_direction");
    if (basis === "net_export") {
        if (row.export_limit_mw === null || row.export_limit_mw <= 0)
            add("unsupported_export_limit");
        if (row.storage.present || row.other_generation.present)
            add("unsupported_site_equipment");
    } else {
        if (row.inverter_capacity_mw === null || row.inverter_capacity_mw <= 0)
            add("missing_inverter_capacity");
        if (
            row.export_limit_mw !== null &&
            ((row.inverter_capacity_mw !== null &&
                row.export_limit_mw < row.inverter_capacity_mw) ||
                (row.inverter_capacity_mw === null && row.export_limit_mw <= 0))
        )
            add("unsupported_export_limit");
        if (row.storage.present && row.storage.coupling !== "ac")
            add("unsupported_site_equipment");
    }
    return list;
}
