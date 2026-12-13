import { decimalValue } from "./decimal";
import type { PowerUnit } from "./registration-draft";

export type OnboardingStep = "where" | "mount" | "licence" | "size" | "review";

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
        licence: ["licence_choice", "seller", "seller_other", "eic"],
        size: [
            "dc_capacity_mw",
            "permitted_power_mw",
            "surplus_to_grid",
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

// In kW mode, a dot followed by exact three digits (e.g. "1.200") is a Turkish thousands separator
// and is refused rather than silently misread as 1.2 kW.
const KW_THOUSANDS_DOT = /\.\d{3}$/;

function parsePowerInput(text: string, unit: PowerUnit): number | undefined {
    const trimmed = text.trim();
    if (!trimmed) return undefined;
    if (unit === "kW" && KW_THOUSANDS_DOT.test(trimmed)) return Number.NaN;
    const parsed = decimalValue(trimmed);
    if (parsed === undefined || Number.isNaN(parsed) || parsed <= 0) {
        return Number.NaN;
    }
    return parsed;
}

export function powerToMw(text: string, unit: PowerUnit): number | undefined {
    const parsed = parsePowerInput(text, unit);
    if (parsed === undefined || Number.isNaN(parsed)) return parsed;
    return unit === "kW" ? Number((parsed / 1000).toPrecision(12)) : parsed;
}

export function convertPowerText(
    text: string,
    from: PowerUnit,
    to: PowerUnit,
    decimal: string,
): string {
    if (from === to) return text;
    const parsed = parsePowerInput(text, from);
    if (parsed === undefined || Number.isNaN(parsed)) return text;
    const converted =
        from === "kW"
            ? Number((parsed / 1000).toPrecision(12))
            : Number((parsed * 1000).toPrecision(12));
    return String(converted).replace(".", decimal);
}

export function otherUnitPower(
    text: string,
    unit: PowerUnit,
): { value: number; unit: PowerUnit } | null {
    const parsed = parsePowerInput(text, unit);
    if (parsed === undefined || Number.isNaN(parsed)) return null;
    return unit === "kW"
        ? { value: Number((parsed / 1000).toPrecision(12)), unit: "MW" }
        : { value: Number((parsed * 1000).toPrecision(12)), unit: "kW" };
}
