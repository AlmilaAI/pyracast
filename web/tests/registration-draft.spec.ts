import { expect, test } from "@playwright/test";
import {
    canKeepDraft,
    clearAllPlantDrafts,
    clearDraft,
    clearOtherPlantDrafts,
    clearUserPlantDrafts,
    draftKey,
    readDraft,
    writeDraft,
    type DraftPolicy,
    type DraftScope,
    type StorageLike,
} from "../src/features/portfolio/registration-draft";

class MemoryStorage implements StorageLike {
    private readonly items = new Map<string, string>();
    public throwQuota = false;

    get length(): number {
        return this.items.size;
    }

    key(index: number): string | null {
        return Array.from(this.items.keys())[index] ?? null;
    }

    getItem(key: string): string | null {
        return this.items.get(key) ?? null;
    }

    setItem(key: string, value: string): void {
        if (this.throwQuota) {
            throw new DOMException("Quota exceeded", "QuotaExceededError");
        }
        this.items.set(key, value);
    }

    removeItem(key: string): void {
        this.items.delete(key);
    }

    keys(): string[] {
        return Array.from(this.items.keys());
    }
}

const allowed: DraftPolicy = {
    isPlatformAccount: false,
    keepAllowed: true,
    deviceStorageOff: false,
};

const samplePayload = {
    sessionTag: "tag-1",
    step: "licence" as const,
    checkedLocation: { latitude: 38.5, longitude: 32.5 },
    powerUnit: "kW" as const,
    powerUnitExplicit: true,
    answers: {
        name: "Roof One",
        latitude: "38.5",
        longitude: "32.5",
        mount_card: "roof" as const,
        direction: "east_west" as const,
        mount_other: "",
        licence_choice: "unlicensed_own_site" as const,
        seller: "" as const,
        seller_other: "",
        eic: "",
        eic_registered_name: "",
        scheme: "" as const,
        scheme_ends_on: "",
        dc_capacity_text: "1200",
        permitted_power_mode: "enter" as const,
        permitted_power_text: "1000",
        zero_export_device: "no" as const,
        production_start: "2025-10-01",
        site_equipment: "none" as const,
    },
    overrides: [],
};

test("browser draft store saves, restores, scopes and clears per device-storage policy", () => {
    const storage = new MemoryStorage();
    const scopeNew: DraftScope = { userId: 7, tenantId: 12 };
    const scopeStored: DraftScope = { userId: 7, tenantId: 12, siteId: 99 };
    const otherUser: DraftScope = { userId: 8, tenantId: 12 };

    expect(draftKey(scopeNew)).toBe("pyracast.plantDraft.v1.7.12.new");
    expect(draftKey(scopeStored)).toBe("pyracast.plantDraft.v1.7.12.99");

    // Save and restore per (userId, tenantId, target).
    expect(
        writeDraft(scopeNew, samplePayload, { policy: allowed, storage }),
    ).toBe(true);
    expect(
        writeDraft(
            scopeStored,
            { ...samplePayload, step: "size", powerUnit: "MW" },
            { policy: allowed, storage },
        ),
    ).toBe(true);
    expect(
        writeDraft(otherUser, samplePayload, { policy: allowed, storage }),
    ).toBe(true);

    const restoredNew = readDraft(scopeNew, {
        sessionTag: "tag-1",
        policy: allowed,
        storage,
    });
    expect(restoredNew?.version).toBe(2);
    expect(restoredNew?.step).toBe("licence");
    expect(restoredNew?.powerUnit).toBe("kW");
    expect(restoredNew?.answers.name).toBe("Roof One");

    const restoredStored = readDraft(scopeStored, {
        sessionTag: "tag-1",
        policy: allowed,
        storage,
    });
    expect(restoredStored?.step).toBe("size");
    expect(restoredStored?.powerUnit).toBe("MW");

    // Explicit clear removes only that draft.
    clearDraft(scopeStored, storage);
    expect(
        readDraft(scopeStored, {
            sessionTag: "tag-1",
            policy: allowed,
            storage,
        }),
    ).toBeNull();
    expect(
        readDraft(scopeNew, { sessionTag: "tag-1", policy: allowed, storage }),
    ).not.toBeNull();

    // Session tag mismatch discards and deletes the key.
    expect(
        readDraft(scopeNew, { sessionTag: "tag-2", policy: allowed, storage }),
    ).toBeNull();
    expect(storage.getItem(draftKey(scopeNew))).toBeNull();

    // Corrupt JSON and wrong version discard and delete the key.
    storage.setItem(draftKey(scopeNew), "{not-json");
    expect(
        readDraft(scopeNew, { sessionTag: "tag-1", policy: allowed, storage }),
    ).toBeNull();
    expect(storage.getItem(draftKey(scopeNew))).toBeNull();

    // Old v1 drafts are dropped without compatibility layers.
    storage.setItem(
        draftKey(scopeNew),
        JSON.stringify({ ...samplePayload, version: 1 }),
    );
    expect(
        readDraft(scopeNew, { sessionTag: "tag-1", policy: allowed, storage }),
    ).toBeNull();
    expect(storage.getItem(draftKey(scopeNew))).toBeNull();

    storage.setItem(
        draftKey(scopeNew),
        JSON.stringify({ ...samplePayload, version: 99 }),
    );
    expect(
        readDraft(scopeNew, { sessionTag: "tag-1", policy: allowed, storage }),
    ).toBeNull();
    expect(storage.getItem(draftKey(scopeNew))).toBeNull();

    // clearUserPlantDrafts clears only that user; clearAllPlantDrafts clears all drafts and leaves unrelated keys.
    storage.setItem("unrelated.key", "keep");
    writeDraft(scopeNew, samplePayload, { policy: allowed, storage });
    writeDraft(otherUser, samplePayload, { policy: allowed, storage });
    clearUserPlantDrafts(7, storage);
    expect(storage.getItem(draftKey(scopeNew))).toBeNull();
    expect(storage.getItem(draftKey(otherUser))).not.toBeNull();
    clearAllPlantDrafts(storage);
    expect(storage.getItem(draftKey(otherUser))).toBeNull();
    expect(storage.getItem("unrelated.key")).toBe("keep");

    // Policy guards: platform account, disallowed keeping (support visit), deviceStorageOff refuse reads and writes.
    for (const denied of [
        { ...allowed, isPlatformAccount: true },
        { ...allowed, keepAllowed: false },
        { ...allowed, deviceStorageOff: true },
    ]) {
        expect(canKeepDraft(denied)).toBe(false);
        writeDraft(scopeNew, samplePayload, { policy: allowed, storage });
        expect(
            writeDraft(scopeNew, samplePayload, { policy: denied, storage }),
        ).toBe(false);
        expect(storage.getItem(draftKey(scopeNew))).toBeNull();
        expect(
            readDraft(scopeNew, {
                sessionTag: "tag-1",
                policy: denied,
                storage,
            }),
        ).toBeNull();
    }

    // QuotaExceededError degrades cleanly without throwing.
    storage.throwQuota = true;
    expect(
        writeDraft(scopeNew, samplePayload, { policy: allowed, storage }),
    ).toBe(false);
    storage.throwQuota = false;

    // Invalid stored shapes are rejected and removed.
    for (const invalid of [
        null,
        [],
        { ...samplePayload, version: 2, sessionTag: "" },
        { ...samplePayload, version: 2, step: "unknown" },
        { ...samplePayload, version: 2, step: "found" },
        { ...samplePayload, version: 2, powerUnit: "GW" },
        { ...samplePayload, version: 2, powerUnitExplicit: "yes" },
        { ...samplePayload, version: 2, overrides: "bad" },
        { ...samplePayload, version: 2, checkedLocation: { latitude: "x" } },
        { ...samplePayload, version: 2, answers: null },
        {
            ...samplePayload,
            version: 2,
            answers: { ...samplePayload.answers, name: 123 },
        },
    ]) {
        storage.setItem(draftKey(scopeNew), JSON.stringify(invalid));
        expect(
            readDraft(scopeNew, {
                sessionTag: "tag-1",
                policy: allowed,
                storage,
            }),
        ).toBeNull();
        expect(storage.getItem(draftKey(scopeNew))).toBeNull();
    }

    // Null storage and throwing storage methods degrade cleanly.
    expect(
        readDraft(scopeNew, {
            sessionTag: "tag-1",
            policy: allowed,
            storage: null,
        }),
    ).toBeNull();
    expect(
        writeDraft(scopeNew, samplePayload, { policy: allowed, storage: null }),
    ).toBe(false);
    clearDraft(scopeNew, null);
    clearUserPlantDrafts(7, null);
    clearAllPlantDrafts(null);

    const broken: StorageLike = {
        get length(): number {
            throw new Error("blocked");
        },
        key() {
            throw new Error("blocked");
        },
        getItem() {
            throw new Error("blocked");
        },
        setItem() {
            throw new Error("blocked");
        },
        removeItem() {
            throw new Error("blocked");
        },
    };
    expect(
        readDraft(scopeNew, {
            sessionTag: "tag-1",
            policy: allowed,
            storage: broken,
        }),
    ).toBeNull();
    clearDraft(scopeNew, broken);
    clearUserPlantDrafts(7, broken);
    clearAllPlantDrafts(broken);
    clearOtherPlantDrafts({ userId: 7, sessionTag: "tag-1" }, null);
    clearOtherPlantDrafts({ userId: 7, sessionTag: "tag-1" }, broken);
});

test("clearOtherPlantDrafts keeps only the present user's valid drafts of this session", () => {
    const storage = new MemoryStorage();
    const ownCurrent: DraftScope = { userId: 7, tenantId: 12 };
    const ownOldSession: DraftScope = { userId: 7, tenantId: 12, siteId: 99 };
    const otherUser: DraftScope = { userId: 8, tenantId: 12 };
    const prefixCollision: DraftScope = { userId: 70, tenantId: 12 };

    writeDraft(ownCurrent, samplePayload, { policy: allowed, storage });
    writeDraft(
        ownOldSession,
        { ...samplePayload, sessionTag: "tag-old" },
        { policy: allowed, storage },
    );
    writeDraft(otherUser, samplePayload, { policy: allowed, storage });
    writeDraft(prefixCollision, samplePayload, { policy: allowed, storage });
    storage.setItem(
        draftKey({ userId: 7, tenantId: 12, siteId: 101 }),
        "{corrupt",
    );
    storage.setItem(
        draftKey({ userId: 7, tenantId: 12, siteId: 102 }),
        JSON.stringify({ ...samplePayload, version: 99 }),
    );
    storage.setItem(
        draftKey({ userId: 7, tenantId: 12, siteId: 103 }),
        JSON.stringify({ ...samplePayload, version: 1, sessionTag: "" }),
    );
    storage.setItem("unrelated.key", "keep");

    clearOtherPlantDrafts({ userId: 7, sessionTag: "tag-1" }, storage);

    expect(storage.getItem(draftKey(ownCurrent))).not.toBeNull();
    expect(storage.getItem(draftKey(ownOldSession))).toBeNull();
    expect(storage.getItem(draftKey(otherUser))).toBeNull();
    expect(storage.getItem(draftKey(prefixCollision))).toBeNull();
    expect(
        storage.getItem(draftKey({ userId: 7, tenantId: 12, siteId: 101 })),
    ).toBeNull();
    expect(
        storage.getItem(draftKey({ userId: 7, tenantId: 12, siteId: 102 })),
    ).toBeNull();
    expect(
        storage.getItem(draftKey({ userId: 7, tenantId: 12, siteId: 103 })),
    ).toBeNull();
    expect(storage.getItem("unrelated.key")).toBe("keep");

    // Empty sessionTag or null session removes every draft, leaving unrelated keys.
    clearOtherPlantDrafts({ userId: 7, sessionTag: "" }, storage);
    expect(storage.getItem(draftKey(ownCurrent))).toBeNull();
    expect(storage.getItem("unrelated.key")).toBe("keep");

    writeDraft(ownCurrent, samplePayload, { policy: allowed, storage });
    clearOtherPlantDrafts(null, storage);
    expect(storage.getItem(draftKey(ownCurrent))).toBeNull();
    expect(storage.getItem("unrelated.key")).toBe("keep");
});
