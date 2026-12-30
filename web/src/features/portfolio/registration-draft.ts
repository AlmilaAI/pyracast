import {
    DRAFT_PREFIX,
    DRAFT_VERSION,
    browserStorage,
    type StorageLike,
} from "./registration-draft-clear";

export {
    clearAllPlantDrafts,
    clearOtherPlantDrafts,
    clearUserPlantDrafts,
} from "./registration-draft-clear";
export type { StorageLike } from "./registration-draft-clear";

export type DraftStep =
    "find" | "found" | "where" | "mount" | "licence" | "size" | "review";
export type PowerUnit = "kW" | "MW";

export type MountCardValue =
    "roof" | "ground_fixed" | "tracker" | "dual_axis" | "other";
export type PanelDirectionValue =
    | "south"
    | "south_east"
    | "south_west"
    | "east"
    | "west"
    | "north_east"
    | "north_west"
    | "north"
    | "east_west"
    | "several_directions"
    | "not_sure";
export type RegistrationLicenceValue =
    "licensed" | "unlicensed_own_site" | "unlicensed_all_grid";
export type RegistrationSellerValue =
    "self" | "aggregator" | "other" | "not_sure";
export type RegistrationSchemeValue = "market" | "yekdem" | "yeka" | "other";
export type ZeroExportDeviceValue = "no" | "yes" | "not_sure";
export type SiteEquipmentValue =
    "none" | "storage" | "other_generation" | "both";

export type DraftPolicy = {
    isPlatformAccount: boolean;
    keepAllowed: boolean;
    deviceStorageOff: boolean;
};

export type DraftScope = {
    userId: number;
    tenantId: number;
    siteId?: number;
};

export type DraftAnswers = {
    name: string;
    latitude: string;
    longitude: string;
    mount_card: MountCardValue | "";
    direction: PanelDirectionValue | "";
    mount_other: string;
    licence_choice: RegistrationLicenceValue | "";
    seller: RegistrationSellerValue | "";
    seller_other: string;
    eic: string;
    eic_registered_name: string;
    scheme: RegistrationSchemeValue | "";
    scheme_ends_on: string;
    dc_capacity_text: string;
    permitted_power_mode: "enter" | "not_sure" | "";
    permitted_power_text: string;
    zero_export_device: ZeroExportDeviceValue | "";
    production_start: string;
    site_equipment: SiteEquipmentValue | "";
};

export type DraftOverride = {
    position: number;
    dc_share?: string;
    placement?: "ground" | "roof";
    tilt?: number;
    azimuth?: number;
    gamma_pdc?: number;
    thermal_class?: "freestanding" | "semi_integrated" | "insulated";
};

export type FoundPlantMeta = {
    registeredName: string;
    province: string;
    publicFields: string[];
    missingKeys: string[];
};

export type RegistrationDraft = {
    step: DraftStep;
    checkedLocation: { latitude: number; longitude: number } | null;
    powerUnit: PowerUnit;
    powerUnitExplicit: boolean;
    answers: DraftAnswers;
    overrides: DraftOverride[];
    inverterCapacityMw?: number;
    foundPlant?: FoundPlantMeta;
};

export type ReviewCorrections = Pick<
    RegistrationDraft,
    "overrides" | "inverterCapacityMw"
>;

export type DraftPayload = RegistrationDraft & { sessionTag: string };

export type StoredDraft = DraftPayload & {
    version: 2;
};

const VALID_STEPS: ReadonlySet<string> = new Set<DraftStep>([
    "find",
    "found",
    "where",
    "mount",
    "licence",
    "size",
    "review",
]);
const VALID_UNITS: ReadonlySet<string> = new Set<PowerUnit>(["kW", "MW"]);

export function canKeepDraft(policy: DraftPolicy): boolean {
    return (
        !policy.isPlatformAccount &&
        policy.keepAllowed &&
        !policy.deviceStorageOff
    );
}

export function draftKey(scope: DraftScope): string {
    const target = scope.siteId === undefined ? "new" : String(scope.siteId);
    return `${DRAFT_PREFIX}${scope.userId}.${scope.tenantId}.${target}`;
}

function isObject(value: unknown): value is Record<string, unknown> {
    return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStringArray(value: unknown): value is string[] {
    return (
        Array.isArray(value) && value.every((item) => typeof item === "string")
    );
}

function isValidFoundPlant(value: unknown): value is FoundPlantMeta {
    if (!isObject(value)) return false;
    return (
        typeof value.registeredName === "string" &&
        typeof value.province === "string" &&
        isStringArray(value.publicFields) &&
        isStringArray(value.missingKeys)
    );
}

function isValidDraft(value: unknown): value is StoredDraft {
    if (!isObject(value)) return false;
    if (value.version !== DRAFT_VERSION) return false;
    if (typeof value.sessionTag !== "string" || !value.sessionTag) return false;
    if (typeof value.step !== "string" || !VALID_STEPS.has(value.step))
        return false;
    if (
        typeof value.powerUnit !== "string" ||
        !VALID_UNITS.has(value.powerUnit)
    )
        return false;
    if (typeof value.powerUnitExplicit !== "boolean") return false;
    if (!Array.isArray(value.overrides)) return false;
    if (
        value.inverterCapacityMw !== undefined &&
        typeof value.inverterCapacityMw !== "number"
    )
        return false;
    if (value.foundPlant !== undefined && !isValidFoundPlant(value.foundPlant))
        return false;
    if (value.step === "found" && !isValidFoundPlant(value.foundPlant))
        return false;
    if (value.checkedLocation !== null) {
        if (
            !isObject(value.checkedLocation) ||
            typeof value.checkedLocation.latitude !== "number" ||
            typeof value.checkedLocation.longitude !== "number"
        ) {
            return false;
        }
    }
    if (!isObject(value.answers)) return false;
    const answers = value.answers;
    const stringFields: readonly (keyof DraftAnswers)[] = [
        "name",
        "latitude",
        "longitude",
        "mount_card",
        "direction",
        "mount_other",
        "licence_choice",
        "seller",
        "seller_other",
        "eic",
        "eic_registered_name",
        "scheme",
        "scheme_ends_on",
        "dc_capacity_text",
        "permitted_power_mode",
        "permitted_power_text",
        "zero_export_device",
        "production_start",
        "site_equipment",
    ];
    return stringFields.every((field) => typeof answers[field] === "string");
}

function safeRemove(store: StorageLike | null, key: string): void {
    if (!store) return;
    try {
        store.removeItem(key);
    } catch {
        // Storage unavailable or blocked; degrade cleanly.
    }
}

export function readDraft(
    scope: DraftScope,
    {
        sessionTag,
        policy,
        storage = browserStorage(),
    }: {
        sessionTag: string;
        policy: DraftPolicy;
        storage?: StorageLike | null;
    },
): StoredDraft | null {
    const key = draftKey(scope);
    if (!storage || !sessionTag) return null;
    if (!canKeepDraft(policy)) {
        safeRemove(storage, key);
        return null;
    }
    let raw: string | null;
    try {
        raw = storage.getItem(key);
    } catch {
        return null;
    }
    if (raw === null) return null;
    try {
        const parsed: unknown = JSON.parse(raw);
        if (!isValidDraft(parsed) || parsed.sessionTag !== sessionTag) {
            safeRemove(storage, key);
            return null;
        }
        return parsed;
    } catch {
        safeRemove(storage, key);
        return null;
    }
}

function storedText(payload: DraftPayload): string {
    return JSON.stringify({
        ...payload,
        version: DRAFT_VERSION,
    } satisfies StoredDraft);
}

/** Whether the browser still holds exactly this draft; another tab can replace or remove it. */
export function holdsDraft(
    scope: DraftScope,
    payload: DraftPayload,
    storage: StorageLike | null = browserStorage(),
): boolean {
    try {
        return storage?.getItem(draftKey(scope)) === storedText(payload);
    } catch {
        return false;
    }
}

export function writeDraft(
    scope: DraftScope,
    payload: DraftPayload,
    {
        policy,
        storage = browserStorage(),
    }: {
        policy: DraftPolicy;
        storage?: StorageLike | null;
    },
): boolean {
    const key = draftKey(scope);
    if (!storage) return false;
    if (!canKeepDraft(policy) || !payload.sessionTag) {
        safeRemove(storage, key);
        return false;
    }
    try {
        storage.setItem(key, storedText(payload));
        return true;
    } catch {
        return false;
    }
}

export function clearDraft(
    scope: DraftScope,
    storage: StorageLike | null = browserStorage(),
): void {
    safeRemove(storage, draftKey(scope));
}
