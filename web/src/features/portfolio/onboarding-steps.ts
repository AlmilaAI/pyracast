import {
    ambiguousThousandsDot,
    formatEditableDecimal,
    type ThousandsDotIssue,
} from "@/lib/format/number";
import { decimalValue } from "./decimal";
import type { DraftStep, PowerUnit } from "./registration-draft";

export type OnboardingStep = "where" | "mount" | "licence" | "size" | "review";
export type WizardStep = DraftStep;

export function onboardingSteps(existing: boolean): OnboardingStep[] {
    return existing
        ? ["mount", "licence", "size", "review"]
        : ["where", "mount", "licence", "size", "review"];
}

function stepFields(existing: boolean): Record<OnboardingStep, string[]> {
    return {
        where: existing ? [] : ["latitude", "longitude", "name"],
        mount: [
            ...(existing ? ["name"] : []),
            "mount_card",
            "direction",
            "mount_other",
        ],
        licence: [
            "licence_choice",
            "seller",
            "seller_other",
            "eic",
            "eic_registered_name",
            "scheme",
            "scheme_ends_on",
        ],
        size: [
            "dc_capacity_mw",
            "permitted_power_mw",
            "zero_export_device",
            "production_start",
            "site_equipment",
        ],
        review: ["array_overrides"],
    };
}

export function refusalTarget(
    refused: readonly string[],
    existing: boolean,
): { step: number; field: string } | null {
    const fields = stepFields(existing);
    for (const [step, name] of onboardingSteps(existing).entries()) {
        const field = fields[name].find((candidate) =>
            refused.includes(candidate),
        );
        if (field) return { step, field };
    }
    return null;
}

export function unplacedFields(
    refused: Readonly<Record<string, string>>,
    existing: boolean,
    general: string,
): [string, string][] {
    const shown = new Set(Object.values(stepFields(existing)).flat());
    return Object.entries(refused).filter(
        ([field, message]) => !shown.has(field) && message !== general,
    );
}

export function ambiguousPower(
    text: string,
    unit: PowerUnit,
    locale: string,
): ThousandsDotIssue | null {
    return ambiguousThousandsDot(
        text,
        unit === "kW" ? 1000 : 1,
        undefined,
        null,
        locale,
    );
}

// The draft keeps only the typed text, so a chosen decimal is written in a form with one reading:
// "24.525" kW becomes "24,525" in Turkish and "24.5250" in English.
export function decimalPowerText(
    decimal: number,
    unit: PowerUnit,
    locale: string,
): string {
    const text = formatEditableDecimal(locale, decimal);
    return ambiguousPower(text, unit, locale) ? `${text}0` : text;
}

function parsePowerInput(
    text: string,
    unit: PowerUnit,
    locale: string,
): number | undefined {
    if (ambiguousPower(text, unit, locale)) return Number.NaN;
    const parsed = decimalValue(text);
    return parsed !== undefined && parsed <= 0 ? Number.NaN : parsed;
}

export function powerToMw(
    text: string,
    unit: PowerUnit,
    locale: string,
): number | undefined {
    const parsed = parsePowerInput(text, unit, locale);
    if (parsed === undefined || Number.isNaN(parsed)) return parsed;
    return unit === "kW" ? Number((parsed / 1000).toPrecision(12)) : parsed;
}

export function powerInUnit(mw: number, unit: PowerUnit): number {
    return unit === "kW" ? Number((mw * 1000).toPrecision(12)) : mw;
}

export function otherUnitPower(
    text: string,
    unit: PowerUnit,
    locale: string,
): { value: number; unit: PowerUnit } | null {
    const parsed = parsePowerInput(text, unit, locale);
    if (parsed === undefined || Number.isNaN(parsed)) return null;
    return unit === "kW"
        ? { value: Number((parsed / 1000).toPrecision(12)), unit: "MW" }
        : { value: powerInUnit(parsed, "kW"), unit: "kW" };
}
