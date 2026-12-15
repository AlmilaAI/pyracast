import { useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";

type Basis = NonNullable<Forecast["forecast_basis"]>;

function AssumedPlantState({
    state,
    stopped,
}: {
    state: NonNullable<Forecast["assumed_state"]>;
    stopped: boolean;
}) {
    const format = useFormat();
    const t = useTranslations("Forecast");
    const panels = format.panelPower(state.panels_mwp, usePlantUnits());
    const count = state.station_count;
    const working = state.stations_in_service;
    const whole = state.whole_plant && !stopped;
    const detail =
        count == null || working == null
            ? t(whole ? "wholePanels" : "panelsInService", { panels })
            : t(whole ? "wholeWithStations" : "inServiceWithStations", {
                  count,
                  working,
                  panels,
              });
    const description = state.since
        ? t("stateSince", {
              state: detail,
              day: format.day(state.since).replaceAll(" ", "\u00a0"),
          })
        : detail;
    return (
        <p className="fine">
            {t(stopped ? "apartFromOutage" : "assumes", { state: description })}
        </p>
    );
}

function BasisDetail({
    basis,
    omitCapacity,
    plan,
}: {
    basis: Basis;
    omitCapacity: boolean;
    plan: boolean;
}) {
    const t = useTranslations("Forecast.basis");
    const column = useTranslations("CsvFile.columns");
    const word = useTranslations("CsvFile.words");
    const format = useFormat();
    const units = usePlantUnits();
    const parts = [];
    if (!omitCapacity)
        parts.push(
            t("panelCapacity", {
                panels: format.panelPower(basis.panel_capacity_mwp, units),
            }),
        );
    if (basis.limit_mw != null && basis.limit_kind) {
        const limit = format.panelPower(basis.limit_mw, {
            ...units,
            dc_power: units.power,
        });
        parts.push(`${word(basis.limit_kind)}: ${limit}`);
    }
    parts.push(`${column("meter_point")}: ${word(basis.measurement_basis)}`);
    if (basis.history_from) {
        const from = format.day(basis.history_from);
        if (basis.history_through) {
            const through = format.day(basis.history_through);
            const days =
                basis.meter_days == null
                    ? ""
                    : ` (${t("measured", { count: basis.meter_days })})`;
            parts.push(`${t("history")}: ${from} – ${through}${days}`);
        } else parts.push(`${column("history_from")}: ${from}`);
    }
    if (basis.configuration_assumed) parts.push(t("settingsAssumed"));
    const text = parts.join(" · ");
    return (
        <p className="fine">
            {plan ? t("planForecast", { basis: text }) : text}
        </p>
    );
}

export function ForecastBasisLine({
    basis,
    state,
    stopped = false,
    plan = false,
}: {
    basis: Basis | null;
    state?: Forecast["assumed_state"];
    stopped?: boolean;
    plan?: boolean;
}) {
    return (
        <>
            {state && <AssumedPlantState state={state} stopped={stopped} />}
            {basis && (
                <BasisDetail
                    basis={basis}
                    omitCapacity={!!state?.whole_plant}
                    plan={plan}
                />
            )}
        </>
    );
}
