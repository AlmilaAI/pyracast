export type OnboardingStep = "location" | "plant";

const declarationFields = [
    "licence_kind",
    "seller",
    "mounting_type",
    "dc_capacity_mw",
    "export_limit_mw",
    "production_start",
    "capacities_from",
    "eic",
];

export function onboardingSteps(existing: boolean): OnboardingStep[] {
    return existing ? ["plant"] : ["location", "plant"];
}

function stepFields(existing: boolean): Record<OnboardingStep, string[]> {
    return existing
        ? { location: [], plant: ["name", ...declarationFields] }
        : {
              location: ["name", "latitude", "longitude"],
              plant: declarationFields,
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
