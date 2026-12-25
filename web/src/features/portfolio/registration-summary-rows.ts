export const REGISTRATION_ANSWER_ROW_ORDER = [
    "location",
    "mount",
    "licence",
    "dc_power",
    "permitted_power",
    "zero_export",
    "production_start",
    "equipment",
] as const;

export const REGISTRATION_ASSUMED_ROW_ORDER = [
    "measurement_point",
    "seller",
    "grid_level",
    "inverter_capacity",
    "export_limit",
    "east_west_share",
] as const;

type RegistrationAnswerRowKey = (typeof REGISTRATION_ANSWER_ROW_ORDER)[number];
type RegistrationAssumedRowKey =
    (typeof REGISTRATION_ASSUMED_ROW_ORDER)[number];
export type RegistrationSummaryRowKey =
    RegistrationAnswerRowKey | RegistrationAssumedRowKey;

export function capitalizeValue(text: string, locale: string): string {
    if (!text) return text;
    return text.slice(0, 1).toLocaleUpperCase(locale) + text.slice(1);
}

export function registrationRowLabels(
    onboarding: (key: string) => string,
    config: (key: string) => string,
    layout: (key: string) => string,
    licenceKind?: "licensed" | "unlicensed" | "unlicensed_own_site" | null,
): Record<RegistrationSummaryRowKey, string> {
    return {
        location: onboarding("location"),
        mount: onboarding("stepHeading.mount"),
        licence: onboarding("stepHeading.licence"),
        dc_power: onboarding("dcPowerLabel"),
        permitted_power:
            licenceKind === "licensed"
                ? onboarding("licensedPowerQuestion")
                : licenceKind === "unlicensed" ||
                    licenceKind === "unlicensed_own_site"
                  ? onboarding("unlicensedPowerQuestion")
                  : onboarding("exportLimitLabel"),
        zero_export: onboarding("zeroExportQuestion"),
        production_start: config("productionStart"),
        equipment: onboarding("equipmentLabel"),
        measurement_point: config("measurementPoint"),
        seller: onboarding("assumedSellerLabel"),
        grid_level: onboarding("gridLevelLabel"),
        inverter_capacity: layout("inverterCapacity"),
        export_limit: onboarding("exportLimitLabel"),
        east_west_share: onboarding("eastWestShareLabel"),
    };
}
