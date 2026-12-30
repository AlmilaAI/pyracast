"use client";
import { useLocale, useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import { useExportPlant } from "@/ui/export-plant";
import { usePlantUnits } from "@/ui/plant-units";
import type { Performance } from "../comparison-figures";
import { planColumn, type PlanColumn } from "../day-forecast";
import { resolvePastDayComparison } from "../past-day-comparison";
import { useDayClock } from "./day-clock";
import { dayMoment, dayView } from "./day-view";
import { figureNames } from "./figure-names";
import { shownDay } from "./model";
import { useReturnHourTrial } from "./use-return-hour-trial";

/** Joins the forecast of a day with its trial, its output and the plant's clock into the one view of it. */
export function useShownDay({
    forecast,
    sentAt,
    comparison,
    onRefresh,
}: {
    forecast: Forecast;
    sentAt: number;
    comparison?: Loaded<Performance>;
    onRefresh?: () => void;
}) {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const plant = useExportPlant();
    const plantUnits = usePlantUnits();
    const shown = shownDay(forecast);
    const issued = shown.kind === "issued";
    const resolution: 15 | 60 =
        forecast.result?.resolution_minutes === 15 ? 15 : 60;
    const trial = useReturnHourTrial({
        forecast,
        issued,
        resolutionMinutes: resolution,
        onRefresh,
    });
    const pastDay = resolvePastDayComparison(comparison, forecast.date);
    const compared = pastDay.kind === "hours" ? pastDay : null;
    const units = compared?.data.display_units ?? plantUnits;
    const moment = dayMoment(
        forecast,
        useDayClock(forecast, sentAt, onRefresh),
        units.regime,
    );
    const plan: PlanColumn = issued
        ? planColumn(
              forecast,
              plant.displayUnits,
              locale,
              trial.data ?? undefined,
          )
        : { kind: "unavailable" };
    const displayed: Forecast = trial.data
        ? {
              ...forecast,
              other_figure: {
                  assumption: "outage_over",
                  result: trial.data.result,
              },
          }
        : forecast;
    const view =
        pastDay.kind === "loading"
            ? null
            : dayView(displayed, moment, {
                  plan,
                  trial: trial.data !== null,
                  units,
                  produced: compared && {
                      day: compared.day,
                      intervalMinutes:
                          compared.data.comparison_interval_minutes,
                  },
              });
    return {
        shown,
        displayed,
        resolution,
        trial,
        pastDay,
        units,
        moment,
        plan,
        view,
        names: view && figureNames(t, view),
    };
}

export type ShownDay = ReturnType<typeof useShownDay>;
