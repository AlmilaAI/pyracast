import { useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";

export function AssumedPlantState({
    state,
    stopped = false,
    forecastDate,
    today = forecastDate,
}: {
    state: NonNullable<Forecast["assumed_state"]>;
    stopped?: boolean;
    forecastDate: string;
    today?: string;
}) {
    const format = useFormat();
    const t = useTranslations("Forecast");
    const units = usePlantUnits();
    if (state.whole_plant) return null;
    const panels = format.panelPower(state.panels_mwp, units);
    const count = state.station_count;
    const working = state.stations_in_service;
    const detail =
        count == null || working == null
            ? panels
            : t("inServiceWithStations", {
                  count,
                  working,
                  panels,
              });
    const description =
        state.since && state.since <= today
            ? t("stateSince", {
                  state: detail,
                  day: format
                      .shortDay(state.since, forecastDate, "short")
                      .replaceAll(" ", "\u00a0"),
              })
            : detail;
    return (
        <p className="fine">
            {t(stopped ? "inServiceOutsideStop" : "inService", {
                state: description,
            })}
        </p>
    );
}
