import type { components } from "@/lib/schema";
import type { ForecastUnavailableReason } from "./forecast-notice";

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
    const {
        arrays,
        export_limit_mw: lim,
        inverter_capacity_mw: inv,
        storage,
        other_generation: other,
    } = row;
    if (
        arrays.some(
            (a) =>
                a.mount === "fixed" &&
                (a.azimuth === null || a.field_sources.azimuth === "assumed"),
        )
    )
        add("undeclared_array_direction");
    if (basis === "net_export") {
        if (lim === null || lim <= 0) add("unsupported_export_limit");
        if (storage.present || other.present) add("unsupported_site_equipment");
    } else {
        if (inv === null || inv <= 0) add("missing_inverter_capacity");
        if (lim !== null && (inv !== null ? lim < inv : lim <= 0))
            add("unsupported_export_limit");
        if (storage.present && storage.coupling !== "ac")
            add("unsupported_site_equipment");
    }
    return list;
}
