import type { Site } from "@/lib/api";
import { decimalPowerText } from "./onboarding-steps";
import type { RegisteredPlantHit } from "./plant-find-step";
import type {
    DraftAnswers,
    MountCardValue,
    PanelDirectionValue,
    RegistrationDraft,
    RegistrationSchemeValue,
    RegistrationSellerValue,
    SiteEquipmentValue,
} from "./registration-draft";
import { canonicalCoordinate } from "./site-location";

export function emptyDraft(existing?: Site): RegistrationDraft {
    return {
        step: existing ? "mount" : "find",
        checkedLocation: null,
        powerUnit: "MW",
        powerUnitExplicit: false,
        answers: {
            name: existing?.name ?? "",
            latitude: existing ? String(existing.latitude) : "",
            longitude: existing ? String(existing.longitude) : "",
            mount_card: "",
            direction: "",
            mount_other: "",
            licence_choice: "",
            seller: "",
            seller_other: "",
            eic: "",
            eic_registered_name: "",
            scheme: "",
            scheme_ends_on: "",
            dc_capacity_text: "",
            permitted_power_mode: "",
            permitted_power_text: "",
            zero_export_device: "",
            production_start: "",
            site_equipment: "none",
        },
        overrides: [],
    };
}

export function mapLinkUrl(latitude: number, longitude: number): string {
    const lat = canonicalCoordinate(latitude);
    const lon = canonicalCoordinate(longitude);
    return `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=16/${lat}/${lon}`;
}

export function draftFromRegisteredPlant(
    plant: RegisteredPlantHit,
    locale: string,
    existing?: Site,
): {
    draft: RegistrationDraft;
    locationToCheck: { latitude: number; longitude: number } | null;
} {
    const base = emptyDraft(existing);
    const facts = plant.known_facts;
    if (!facts) {
        return {
            draft: {
                ...base,
                step: "where",
                answers: {
                    ...base.answers,
                    name: plant.name,
                    licence_choice: "licensed",
                    eic: plant.code,
                    eic_registered_name: plant.name,
                },
            },
            locationToCheck: null,
        };
    }

    const hasLocation = facts.latitude !== null && facts.longitude !== null;
    const mountCard: MountCardValue | "" = facts.mount_card ?? "";
    const direction: PanelDirectionValue | "" = facts.direction ?? "";
    const seller: RegistrationSellerValue | "" =
        facts.seller === "self" ||
        facts.seller === "aggregator" ||
        facts.seller === "other"
            ? facts.seller
            : "";
    const scheme: RegistrationSchemeValue | "" =
        facts.scheme === "market" ||
        facts.scheme === "yekdem" ||
        facts.scheme === "yeka" ||
        facts.scheme === "other"
            ? facts.scheme
            : "";
    const siteEquipment: SiteEquipmentValue | "" =
        facts.site_equipment === "none" ||
        facts.site_equipment === "storage" ||
        facts.site_equipment === "other_generation" ||
        facts.site_equipment === "both"
            ? facts.site_equipment
            : "";

    const publicFields: string[] = ["eic"];
    if (facts.name) publicFields.push("name");
    if (hasLocation) publicFields.push("location");
    if (mountCard) publicFields.push("mount");
    if (seller) publicFields.push("seller");
    if (scheme) publicFields.push("scheme");
    if (facts.dc_capacity_mw !== null) publicFields.push("dc_capacity_mw");
    if (facts.permitted_power_mw !== null)
        publicFields.push("permitted_power_mw");
    if (facts.production_start) publicFields.push("production_start");
    if (siteEquipment) publicFields.push("site_equipment");

    const missingKeys: string[] = [];
    if (!hasLocation) missingKeys.push("location");
    if (!mountCard) missingKeys.push("mount");
    else if (
        (mountCard === "roof" || mountCard === "ground_fixed") &&
        !direction
    )
        missingKeys.push("direction");
    if (facts.dc_capacity_mw === null) missingKeys.push("dc_capacity_mw");
    if (facts.permitted_power_mw === null)
        missingKeys.push("permitted_power_mw");
    if (!facts.production_start) missingKeys.push("production_start");
    if (!seller) missingKeys.push("seller");
    if (!siteEquipment) missingKeys.push("site_equipment");

    const answers: DraftAnswers = {
        ...base.answers,
        name: facts.name ?? plant.name,
        latitude: facts.latitude !== null ? String(facts.latitude) : "",
        longitude: facts.longitude !== null ? String(facts.longitude) : "",
        mount_card: mountCard,
        direction,
        licence_choice: "licensed",
        seller,
        eic: plant.code,
        eic_registered_name: plant.name,
        scheme,
        scheme_ends_on: facts.scheme_ends_on ?? "",
        dc_capacity_text:
            facts.dc_capacity_mw !== null
                ? decimalPowerText(facts.dc_capacity_mw, "MW", locale)
                : "",
        permitted_power_mode: facts.permitted_power_mw !== null ? "enter" : "",
        permitted_power_text:
            facts.permitted_power_mw !== null
                ? decimalPowerText(facts.permitted_power_mw, "MW", locale)
                : "",
        production_start: facts.production_start ?? "",
        site_equipment: siteEquipment,
    };

    return {
        draft: {
            step: "found",
            checkedLocation: null,
            powerUnit: "MW",
            powerUnitExplicit: false,
            answers,
            overrides: [],
            foundPlant: {
                registeredName: plant.name,
                province: facts.province ?? "",
                publicFields,
                missingKeys,
            },
        },
        locationToCheck:
            hasLocation && facts.latitude !== null && facts.longitude !== null
                ? {
                      latitude: canonicalCoordinate(facts.latitude),
                      longitude: canonicalCoordinate(facts.longitude),
                  }
                : null,
    };
}
