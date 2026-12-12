export type DraftStep = "where" | "mount" | "licence" | "size" | "review";
export type PowerUnit = "kW" | "MW";

export type MountCardValue = "roof" | "ground_fixed" | "tracker" | "other";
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
export type RegistrationSellerValue = "self" | "aggregator" | "other";
export type SurplusToGridValue = "yes" | "no" | "not_sure";
export type SiteEquipmentValue =
    "none" | "storage" | "other_generation" | "both";

export type DraftPolicy = {
    isPlatformAccount: boolean;
    supportVisit: boolean;
    deviceStorageOff: boolean;
};

export type DraftScope = {
    userId: number;
    tenantId: number;
    siteId?: number;
};

export type StorageLike = {
    readonly length: number;
    key(index: number): string | null;
    getItem(key: string): string | null;
    setItem(key: string, value: string): void;
    removeItem(key: string): void;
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
    dc_capacity_text: string;
    permitted_power_mode: "enter" | "not_sure" | "";
    permitted_power_text: string;
    surplus_to_grid: SurplusToGridValue | "";
    production_start: string;
    site_equipment: SiteEquipmentValue;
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

export type DraftPayload = {
    sessionTag: string;
    step: DraftStep;
    checkedLocation: { latitude: number; longitude: number } | null;
    powerUnit: PowerUnit;
    powerUnitExplicit: boolean;
    answers: DraftAnswers;
    overrides: DraftOverride[];
};

export type StoredDraft = DraftPayload & {
    version: 1;
};

const DRAFT_PREFIX = "pyracast.plantDraft.v1.";
const DRAFT_VERSION = 1;
const VALID_STEPS: ReadonlySet<string> = new Set<DraftStep>([
    "where",
    "mount",
    "licence",
    "size",
    "review",
]);
const VALID_UNITS: ReadonlySet<string> = new Set<PowerUnit>(["kW", "MW"]);

function browserStorage(): StorageLike | null {
    if (typeof window === "undefined") return null;
    try {
        return window.localStorage;
    } catch {
        return null;
    }
}

export function canKeepDraft(policy: DraftPolicy): boolean {
    return (
        !policy.isPlatformAccount &&
        !policy.supportVisit &&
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
        "dc_capacity_text",
        "permitted_power_mode",
        "permitted_power_text",
        "surplus_to_grid",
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
    const stored: StoredDraft = { ...payload, version: DRAFT_VERSION };
    try {
        storage.setItem(key, JSON.stringify(stored));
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

function matchingKeys(storage: StorageLike, prefix: string): readonly string[] {
    const keys: string[] = [];
    for (let index = 0; index < storage.length; index += 1) {
        const name = storage.key(index);
        if (name && name.startsWith(prefix)) keys.push(name);
    }
    return keys;
}

export function clearUserPlantDrafts(
    userId: number,
    storage: StorageLike | null = browserStorage(),
): void {
    if (!storage) return;
    try {
        for (const key of matchingKeys(storage, `${DRAFT_PREFIX}${userId}.`)) {
            storage.removeItem(key);
        }
    } catch {
        // Storage unavailable; degrade cleanly.
    }
}

export function clearAllPlantDrafts(
    storage: StorageLike | null = browserStorage(),
): void {
    if (!storage) return;
    try {
        for (const key of matchingKeys(storage, DRAFT_PREFIX)) {
            storage.removeItem(key);
        }
    } catch {
        // Storage unavailable; degrade cleanly.
    }
}
