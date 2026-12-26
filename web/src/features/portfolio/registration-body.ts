import type { components } from "@/lib/schema";
import { normalizeEic } from "@/lib/eic";
import { powerToMw } from "./onboarding-steps";
import type {
    DraftAnswers,
    PowerUnit,
    ReviewCorrections,
} from "./registration-draft";

type PlantBody = components["schemas"]["PlantRegistrationInput"];

const ENDING_SCHEMES = new Set(["yekdem", "yeka", "other"]);

export function buildPlantBody(
    answers: DraftAnswers,
    powerUnit: PowerUnit,
    { overrides, inverterCapacityMw }: ReviewCorrections,
    locale: string,
): PlantBody | null {
    if (!answers.mount_card || !answers.licence_choice) return null;
    if (
        (answers.mount_card === "roof" ||
            answers.mount_card === "ground_fixed") &&
        !answers.direction
    )
        return null;
    if (answers.mount_card === "other" && !answers.mount_other.trim())
        return null;
    if (!answers.name.trim() || !answers.production_start) return null;
    if (!answers.site_equipment) return null;
    const dcMw = powerToMw(answers.dc_capacity_text, powerUnit, locale);
    if (dcMw === undefined || Number.isNaN(dcMw)) return null;
    let permittedMw: number | null = null;
    if (answers.permitted_power_mode === "enter") {
        const parsed = powerToMw(
            answers.permitted_power_text,
            powerUnit,
            locale,
        );
        if (parsed === undefined || Number.isNaN(parsed)) return null;
        permittedMw = parsed;
    } else if (answers.permitted_power_mode !== "not_sure") {
        return null;
    }
    const licensed = answers.licence_choice === "licensed";
    const normalizedEic = licensed ? normalizeEic(answers.eic) : "";
    const registeredName =
        licensed && normalizedEic ? answers.eic_registered_name.trim() : "";
    const scheme = licensed && answers.scheme ? answers.scheme : null;
    const schemeEndsOn =
        scheme && ENDING_SCHEMES.has(scheme) && answers.scheme_ends_on
            ? answers.scheme_ends_on
            : null;
    return {
        name: answers.name.trim(),
        mount_card: answers.mount_card,
        ...(answers.mount_card === "roof" ||
        answers.mount_card === "ground_fixed"
            ? { direction: answers.direction || null }
            : {}),
        ...(answers.mount_card === "other"
            ? { mount_other: answers.mount_other.trim() }
            : {}),
        licence_choice: answers.licence_choice,
        ...(licensed
            ? {
                  seller:
                      answers.seller && answers.seller !== "not_sure"
                          ? answers.seller
                          : null,
                  ...(answers.seller === "other"
                      ? { seller_other: answers.seller_other.trim() }
                      : {}),
                  ...(normalizedEic ? { eic: normalizedEic } : {}),
                  ...(registeredName
                      ? { eic_registered_name: registeredName }
                      : {}),
                  ...(scheme ? { scheme } : {}),
                  ...(schemeEndsOn ? { scheme_ends_on: schemeEndsOn } : {}),
              }
            : {}),
        dc_capacity_mw: dcMw,
        permitted_power_mw: permittedMw,
        ...(inverterCapacityMw === undefined
            ? {}
            : { inverter_capacity_mw: inverterCapacityMw }),
        ...(answers.licence_choice === "unlicensed_own_site"
            ? { zero_export_device: answers.zero_export_device || null }
            : {}),
        production_start: answers.production_start,
        site_equipment: answers.site_equipment,
        ...(overrides.length > 0 ? { array_overrides: overrides } : {}),
    };
}
