"use client";
import { useTranslations } from "next-intl";
import { ApiError, DisplayError } from "@/lib/api/errors";
import { fromPlantDay, fromPlantInput, toPlantInput } from "@/lib/format/time";
import { dayAfter, isAhead, lastDayOf } from "@/lib/outage-days";
import { Field, formText } from "@/ui/form";
import { RadioGroup } from "@/ui/radio-group";
import {
    OutageTimeField,
    plantInstant,
    type PeriodFieldName,
    type Translate,
} from "./outage-time";

export type EndChoice = "given" | "unknown";
const END_CHOICE = "end_choice";

// `ends` is an instant or empty; a partial loss, which covers whole plant days, shows and takes its last day.
export function EndFields({
    name = "ends_at",
    partial,
    ahead,
    timezone,
    starts,
    ends,
    text,
    original,
    choice,
    onChoice,
    onEdit,
}: {
    name?: PeriodFieldName;
    partial: boolean;
    // A job still ahead has a planned end, so nobody is asked whether it is known.
    ahead: boolean;
    timezone: string;
    starts: string;
    ends: string;
    text: string;
    original: string;
    choice: EndChoice | undefined;
    onChoice: (choice: EndChoice) => void;
    onEdit: (text: string) => void;
}) {
    const t = useTranslations("Outages");
    const given = ahead || choice === "given";
    const estimated =
        !ahead && choice !== "unknown" && (!given || (!!ends && isAhead(ends)));
    return (
        <>
            {ahead ? (
                name === "ends_at" && (
                    <input type="hidden" name={END_CHOICE} value="given" />
                )
            ) : (
                <RadioGroup
                    name={END_CHOICE}
                    legend={t("resolvedAt")}
                    value={choice ?? ""}
                    options={[
                        ["given", t(partial ? "endByDay" : "endByTime")],
                        ["unknown", t("endUnknown")],
                    ]}
                    hint={estimated ? t("endEstimateHelp") : undefined}
                    required
                    onChange={onChoice}
                />
            )}
            {given &&
                (partial ? (
                    <Field
                        label={t("lastDay")}
                        name={name}
                        type="date"
                        value={ends && lastDayOf(ends, timezone)}
                        min={toPlantInput(starts, timezone).slice(0, 10)}
                        hint={t("wholeDaysHelp")}
                        onChange={(event) => {
                            const day = event.currentTarget.value;
                            onEdit(day && `${dayAfter(day)}T00:00`);
                        }}
                        required
                    />
                ) : (
                    <OutageTimeField
                        label={t("endMoment")}
                        name={name}
                        timezone={timezone}
                        value={text}
                        original={original}
                        onEdit={onEdit}
                        required
                    />
                ))}
        </>
    );
}

export function plantMidnight(day: string, timezone: string, t: Translate) {
    const midnight = fromPlantDay(day, timezone);
    if (!midnight) throw new DisplayError(t("nonexistentTime"));
    return midnight;
}

export function toInstant(text: string, timezone: string): string {
    return text ? (fromPlantInput(text, timezone) ?? "") : "";
}

function refuseEnd(message: string, name: PeriodFieldName) {
    return new ApiError(message, { fields: { [name]: message } });
}

// Null when the person said that the end is not known.
export function statedEnd(
    data: FormData,
    {
        name = "ends_at",
        starts,
        partial,
        timezone,
        t,
    }: {
        name?: PeriodFieldName;
        starts: string;
        partial: boolean;
        timezone: string;
        t: Translate;
    },
): string | null {
    // Only the first of several periods may go on without an end.
    const choice = name === "ends_at" ? formText(data, END_CHOICE) : "given";
    if (choice === "unknown") return null;
    if (choice !== "given")
        throw new ApiError(t("chooseEnd"), {
            fields: { [END_CHOICE]: t("chooseEnd") },
        });
    const day = formText(data, name);
    const ends = !partial
        ? plantInstant(data, name, timezone, t)
        : day && plantMidnight(dayAfter(day), timezone, t);
    if (!ends) throw refuseEnd(t("chooseEndTime"), name);
    if (Date.parse(ends) <= Date.parse(starts))
        throw refuseEnd(
            t(partial ? "lastDayBeforeFirst" : "resolutionAfterStart"),
            name,
        );
    return ends;
}
