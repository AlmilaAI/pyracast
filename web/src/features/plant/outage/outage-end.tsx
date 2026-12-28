"use client";
import { useTranslations } from "next-intl";
import { ApiError } from "@/lib/api/errors";
import { fromPlantInput } from "@/lib/format/time";
import { isAhead } from "@/lib/outage-days";
import { formText } from "@/ui/form";
import { RadioGroup } from "@/ui/radio-group";
import {
    OutageTimeField,
    plantInstant,
    type PeriodFieldName,
    type Translate,
} from "./outage-time";

export type EndChoice = "given" | "unknown";
const END_CHOICE = "end_choice";

export function EndFields({
    grid,
    name = "ends_at",
    required,
    timezone,
    ends,
    text,
    original,
    choice,
    onChoice,
    onEdit,
}: {
    grid?: boolean;
    name?: PeriodFieldName;
    // Whether nobody is asked if the end is known.
    required: boolean;
    timezone: string;
    ends: string;
    text: string;
    original: string;
    choice: EndChoice | undefined;
    onChoice: (choice: EndChoice) => void;
    onEdit: (text: string) => void;
}) {
    const t = useTranslations("Outages");
    const given = required || choice === "given";
    const estimated =
        !required &&
        choice !== "unknown" &&
        (!given || (!!ends && isAhead(ends)));
    return (
        <>
            {required ? (
                name === "ends_at" && (
                    <input type="hidden" name={END_CHOICE} value="given" />
                )
            ) : (
                <RadioGroup
                    name={END_CHOICE}
                    legend={t("resolvedAt")}
                    value={choice ?? ""}
                    options={[
                        ["given", t("endByTime")],
                        ["unknown", t(grid ? "untilLifted" : "endUnknown")],
                    ]}
                    hint={estimated ? t("endEstimateHelp") : undefined}
                    required
                    onChange={onChoice}
                />
            )}
            {given && (
                <OutageTimeField
                    label={t("endMoment")}
                    name={name}
                    timezone={timezone}
                    value={text}
                    original={original}
                    onEdit={onEdit}
                    required
                />
            )}
        </>
    );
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
    t: Translate,
    {
        name = "ends_at",
        starts,
        timezone,
    }: {
        name?: PeriodFieldName;
        starts: string;
        timezone: string;
    },
): string | null {
    // Only the first of several periods may go on without an end.
    const choice = name === "ends_at" ? formText(data, END_CHOICE) : "given";
    if (choice === "unknown") return null;
    if (choice !== "given")
        throw new ApiError(t("chooseEnd"), {
            fields: { [END_CHOICE]: t("chooseEnd") },
        });
    const ends = plantInstant(data, name, timezone, t);
    if (!ends) throw refuseEnd(t("chooseEndTime"), name);
    if (Date.parse(ends) <= Date.parse(starts))
        throw refuseEnd(t("resolutionAfterStart"), name);
    return ends;
}
