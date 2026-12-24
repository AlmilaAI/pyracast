"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { ApiError, DisplayError } from "@/lib/api/errors";
import { fromPlantDay, plantDay, toPlantInput } from "@/lib/format/time";
import { dayAfter } from "@/lib/outage-days";
import { Field, formText } from "@/ui/form";
import { RadioGroup } from "@/ui/radio-group";
import type { Outage, OutageChange } from "./model";
import { StationGrid } from "./station-grid";

const EARLIER = "earlier";
export const EARLIER_DAY_FIELD = 'input[name="earlier_day"]';

type ReturnTranslate = ReturnType<typeof useTranslations<"OpenLosses">>;

export function partialReturn(
    data: FormData,
    outage: Outage,
    timezone: string,
    t: ReturnTranslate,
): OutageChange {
    const chosen = formText(data, "ends_at");
    const day = chosen === EARLIER ? formText(data, "earlier_day") : chosen;
    const ends_at = day && fromPlantDay(day, timezone);
    if (!ends_at) throw new DisplayError(t("invalidReturn"));
    const change = { action: "resolve", outage, ends_at } as const;
    if (!data.has("stations_offered")) return change;
    const stations_back = data.getAll("stations_back").map(Number);
    if (!stations_back.length)
        throw new ApiError(t("chooseStationsBack"), {
            fields: { stations_back: t("chooseStationsBack") },
        });
    return stations_back.length === outage.stations_out.length
        ? change
        : { ...change, stations_back };
}

// A partial loss counts whole plant days: one that started today can end tomorrow at the earliest.
export function PartialReturnFields({
    outage,
    direct,
    timezone,
    suggestedDay,
}: {
    outage: Outage;
    direct: boolean;
    timezone: string;
    suggestedDay?: string | null;
}) {
    const t = useTranslations("OpenLosses");
    const [{ today, tomorrow, yesterday }] = useState(() => ({
        today: plantDay(timezone),
        tomorrow: plantDay(timezone, 1),
        yesterday: plantDay(timezone, -1),
    }));
    const firstReturnDay = dayAfter(
        toPlantInput(outage.starts_at, timezone).slice(0, 10),
    );
    const suggestsEarlier =
        !!suggestedDay &&
        suggestedDay >= firstReturnDay &&
        suggestedDay < today;
    const [choice, setChoice] = useState(suggestsEarlier ? EARLIER : today);
    const several = outage.stations_out.length > 1;
    return (
        <>
            {several && direct && (
                <>
                    <input type="hidden" name="stations_offered" value="yes" />
                    <StationGrid
                        key={outage.stations_out.join()}
                        name="stations_back"
                        legend={t("stationsBack")}
                        hint={t("stationsBackHelp")}
                        numbers={outage.stations_out}
                        chosen={outage.stations_out}
                    />
                </>
            )}
            {several && !direct && <p>{t("allStationsBack")}</p>}
            {firstReturnDay > today ? (
                <>
                    <p>{t("backFromTomorrow")}</p>
                    <input type="hidden" name="ends_at" value={tomorrow} />
                </>
            ) : (
                <RadioGroup
                    name="ends_at"
                    legend={t("backInServiceFrom")}
                    value={choice}
                    options={[
                        [today, t("today")],
                        [tomorrow, t("tomorrow")],
                        ...(firstReturnDay < today
                            ? [[EARLIER, t("earlierDay")] as const]
                            : []),
                    ]}
                    hint={t("mostlyOutToday")}
                    required
                    onChange={setChoice}
                />
            )}
            {choice === EARLIER && (
                <Field
                    label={t("backInServiceOn")}
                    name="earlier_day"
                    type="date"
                    defaultValue={suggestsEarlier ? suggestedDay : yesterday}
                    min={firstReturnDay}
                    max={yesterday}
                    required
                />
            )}
        </>
    );
}
