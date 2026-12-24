"use client";
import { useLocale, useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { formatShortPlantTime, plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { isPartial, type Effect } from "@/lib/outages";
import type { components } from "@/lib/schema";
import type { DisplayUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";

type IncidentChange = components["schemas"]["IncidentChangeOutput"];
type IncidentKind = components["schemas"]["IncidentKindEnum"];

// A row of a partial effect only when the outage before or after the change has that effect.
const EFFECT_FIELDS = {
    stations_out: "stations_out",
    available_dc_mw: "reduced_capacity",
} as const satisfies Record<string, Effect>;

// Outage fields that forecast calculations read; updates changing only other fields do not change forecasts.
const FORECAST_FIELDS = [
    "effect",
    "starts_at",
    "ends_at",
    "stations_out",
    "available_dc_mw",
] as const;

const INCIDENT_FIELDS = [
    "title",
    "kind",
    "starts_at",
    "ends_at",
    "expected_return_on",
    "effect",
    "stations_out",
    "available_dc_mw",
    "notes",
] as const;

type IncidentField = (typeof INCIDENT_FIELDS)[number];

// The summary above the detail of a new outage names them already.
const SUMMARIZED = new Set<IncidentField>(["title", "starts_at", "ends_at"]);

function sameIncidentValue(
    field: IncidentField,
    left: unknown,
    right: unknown,
): boolean {
    const comparable = (value: unknown) => {
        const plain = Array.isArray(value)
            ? [...new Set(value.map(Number))].sort((a, b) => a - b).join(",")
            : value;
        if (plain === "" || plain === undefined) return null;
        return (field === "starts_at" || field === "ends_at") &&
            typeof plain === "string"
            ? Date.parse(plain)
            : plain;
    };
    return comparable(left) === comparable(right);
}

function changesForecast(
    before: IncidentChange["before"],
    proposed: IncidentChange["values"],
): boolean {
    if (!before || !proposed) return true;
    return FORECAST_FIELDS.some((field) => {
        const effect = EFFECT_FIELDS[field as keyof typeof EFFECT_FIELDS];
        if (effect && before.effect !== effect && proposed.effect !== effect)
            return false;
        return !sameIncidentValue(field, before[field], proposed[field]);
    });
}

export function IncidentProposal({
    incident,
    units,
    showImpact,
    timezone,
}: {
    incident: IncidentChange;
    units: DisplayUnits;
    showImpact: boolean;
    timezone: string;
}) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const before = incident.before;
    const proposed =
        incident.action === "create" || incident.action === "update"
            ? incident.values
            : before;
    const usedBy = (field: IncidentField) => {
        if (field === "expected_return_on")
            return (
                isPartial(before?.effect) ||
                isPartial(proposed?.effect) ||
                before?.expected_return_on != null ||
                proposed?.expected_return_on != null
            );
        const effect = EFFECT_FIELDS[field as keyof typeof EFFECT_FIELDS];
        return (
            !effect || before?.effect === effect || proposed?.effect === effect
        );
    };
    const proposedValueOf = (field: IncidentField) =>
        incident.action === "resolve" && field === "ends_at"
            ? incident.ends_at
            : incident.action === "resolve" && field === "expected_return_on"
              ? null
              : proposed?.[field];
    const show = (
        name: IncidentField,
        value: string | number | readonly number[] | null | undefined,
    ) => {
        if (value === null || value === undefined)
            return name === "ends_at" ? t("ongoing") : MISSING;
        if (typeof value === "number")
            return name === "available_dc_mw"
                ? format.recordedScaled(value, units.scale)
                : format.recorded(value);
        if (typeof value !== "string") return value.join(", ") || MISSING;
        if (name === "effect") return label("OutageEffect", value as Effect);
        if (name === "starts_at" || name === "ends_at")
            return formatShortPlantTime(locale, value, timezone);
        if (name === "expected_return_on")
            return format.shortDay(value, plantDay(timezone));
        if (name === "kind")
            return label("IncidentKind", value as IncidentKind);
        return value || MISSING;
    };
    const rows = INCIDENT_FIELDS.filter(usedBy).filter((field) => {
        const nextValue = proposedValueOf(field);
        if (before) return !sameIncidentValue(field, before[field], nextValue);
        return !SUMMARIZED.has(field) && show(field, nextValue) !== MISSING;
    });
    const changesOutput =
        incident.action === "create" ||
        (incident.action === "update" && changesForecast(before, proposed));
    return (
        <div className="incident-proposal">
            {showImpact &&
                changesOutput &&
                (isPartial(proposed?.effect) ? (
                    <Notice>{t("partialImpact")}</Notice>
                ) : (
                    !proposed?.ends_at && <Notice>{t("openImpact")}</Notice>
                ))}
            {rows.length > 0 && (
                <dl className="incident-proposal-values">
                    {rows.map((field) => {
                        const proposedValue = proposedValueOf(field);
                        const fieldLabel =
                            field === "starts_at"
                                ? t("starts")
                                : field === "ends_at"
                                  ? t("ends")
                                  : field === "available_dc_mw"
                                    ? t("available_dc_mw", {
                                          unit: units.dc_power,
                                      })
                                    : t(field);
                        return (
                            <div key={field}>
                                <dt>{fieldLabel}</dt>
                                <dd>
                                    {before
                                        ? `${show(field, before[field])} → ${show(field, proposedValue)}`
                                        : show(field, proposedValue)}
                                </dd>
                            </div>
                        );
                    })}
                </dl>
            )}
        </div>
    );
}
