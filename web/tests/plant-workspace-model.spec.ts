import { expect, test } from "@playwright/test";
import type { Plant, Site, Tenant } from "../src/lib/api";
import { latestPlant } from "../src/features/plant/latest-plant";
import {
    buildQuickItems,
    filterQuickItems,
} from "../src/features/workspace/quick-switcher-model";
import {
    licensed100MwUnits,
    unlicensed30KwUnits,
    unlicensed800KwUnits,
} from "./support/workspace";

const plant = (parameters_revision: number, fields: Partial<Plant> = {}) =>
    ({
        id: 21,
        name: "East array",
        current_configuration: null,
        parameters: null,
        parameters_revision,
        forecast_interval_minutes: 60,
        capacity: { revision: 1, rows: [] },
        regime: null,
        display_units: licensed100MwUnits,
        ...fields,
    }) as Plant;

test("without a saved answer the server plant is shown", () => {
    const server = plant(1);
    expect(latestPlant(server)).toBe(server);
});

test("a saved answer stands until the server reaches its revision", () => {
    const saved = plant(2, { name: "West array" });
    expect(latestPlant(plant(1), saved)).toBe(saved);
    const caught = plant(2);
    expect(latestPlant(caught, saved)).toBe(caught);
    const newer = plant(3);
    expect(latestPlant(newer, saved)).toBe(newer);
});

test("technical details and capacity each use their latest revision", () => {
    const details = plant(2, { name: "West array" });
    const savedCapacity = {
        revision: 3,
        rows: [
            {
                entry: 1,
                first_day: "2025-10-01",
                state: "current",
                dc_capacity_mw: 5,
                export_limit_mw: 4,
            },
        ],
    } as Plant["capacity"];
    const dated = plant(1, { capacity: savedCapacity });
    expect(latestPlant(details, dated)).toEqual({
        ...details,
        capacity: savedCapacity,
    });
    expect(latestPlant(dated, details)).toEqual({
        ...details,
        capacity: savedCapacity,
    });
});

test("latestPlant preserves display_units from a newer regime or capacity revision", () => {
    const serverLicensed = plant(2, {
        regime: { revision: 1, rows: [] } as unknown as Plant["regime"],
        display_units: licensed100MwUnits,
    });
    const savedUnlicensedNewerRegime = plant(1, {
        regime: { revision: 2, rows: [] } as unknown as Plant["regime"],
        display_units: unlicensed800KwUnits,
    });
    expect(
        latestPlant(serverLicensed, savedUnlicensedNewerRegime).display_units,
    ).toEqual(unlicensed800KwUnits);

    const server800Kw = plant(2, {
        capacity: { revision: 2, rows: [] },
        display_units: unlicensed800KwUnits,
    });
    const saved30KwNewerCapacity = plant(1, {
        capacity: { revision: 3, rows: [] },
        display_units: unlicensed30KwUnits,
    });
    expect(
        latestPlant(server800Kw, saved30KwNewerCapacity).display_units,
    ).toEqual(unlicensed30KwUnits);
});

const quickLabels = {
    workspaceFallback: "Çalışma alanı",
    overview: "Genel bakış",
    inbox: "Değişiklik talepleri",
    members: "Üyeler",
    account: "Hesap",
    section: (section: string) =>
        ({
            forecast: "Tahmin",
            production: "Üretim",
            outages: "Kesintiler",
            settings: "Ayarlar",
            comparison: "Karşılaştırma",
            "error-cost": "Hata maliyeti",
        })[section] ?? section,
};

const tenant = { id: 1, name: "Güneş Enerji" } as Tenant;

function siteWith(overrides: {
    id: number;
    timezone?: string;
    status?: Site["status"];
    configured?: boolean;
    licenceKind?: "licensed" | "unlicensed";
    storage?: boolean;
}): Site {
    return {
        id: overrides.id,
        name: `Site ${overrides.id}`,
        timezone: overrides.timezone ?? "Europe/Istanbul",
        status: overrides.status ?? "approved",
        plant: plant(1, {
            id: 100 + overrides.id,
            name: `Plant ${overrides.id}`,
            current_configuration:
                overrides.configured === false
                    ? null
                    : ({ id: 31 } as Plant["current_configuration"]),
            regime: {
                revision: 1,
                rows: [
                    {
                        state: "current",
                        licence_kind: overrides.licenceKind ?? "licensed",
                    },
                ],
            } as unknown as Plant["regime"],
            capacity: {
                revision: 1,
                rows: [
                    {
                        state: "current",
                        storage: { present: overrides.storage ?? false },
                    },
                ],
            } as unknown as Plant["capacity"],
        }),
    } as Site;
}

test("buildQuickItems indexes comparison and error-cost per #539 eligibility and omits reminders/sales", () => {
    const sites = [
        siteWith({ id: 11 }),
        siteWith({ id: 12, licenceKind: "unlicensed" }),
        siteWith({ id: 13, storage: true }),
        siteWith({ id: 14, timezone: "Europe/Berlin" }),
        siteWith({ id: 15, status: "pending", configured: false }),
        siteWith({ id: 16, status: "rejected", configured: false }),
    ];

    const sectionIds = (siteId: number) =>
        buildQuickItems({
            tenant,
            tenants: [tenant],
            sites,
            pathname: `/app/w/1/plants/${siteId}/forecast/`,
            canManage: true,
            visit: false,
            labels: quickLabels,
        })
            .filter((item) => item.group === "sections")
            .map((item) => [item.id, item.href]);

    expect(sectionIds(11)).toEqual([
        ["section-forecast", "/app/w/1/plants/11/forecast/"],
        ["section-production", "/app/w/1/plants/11/production/"],
        ["section-outages", "/app/w/1/plants/11/outages/"],
        ["section-settings", "/app/w/1/plants/11/settings/"],
        [
            "section-comparison",
            "/app/w/1/plants/11/production/?view=comparison",
        ],
        [
            "section-error-cost",
            "/app/w/1/plants/11/production/?view=error-cost",
        ],
    ]);

    // Unlicensed, storage, and non-TR plants get comparison but never error-cost.
    for (const id of [12, 13, 14]) {
        const ids = sectionIds(id).map(([key]) => key);
        expect(ids).toContain("section-comparison");
        expect(ids).not.toContain("section-error-cost");
    }

    // Never-approved pending/rejected plants get neither comparison nor error-cost.
    for (const id of [15, 16]) {
        const ids = sectionIds(id).map(([key]) => key);
        expect(ids).not.toContain("section-comparison");
        expect(ids).not.toContain("section-error-cost");
    }

    // Diacritic-free Turkish search finds both sub-views.
    const items = buildQuickItems({
        tenant,
        tenants: [tenant],
        sites,
        pathname: "/app/w/1/plants/11/forecast/",
        canManage: true,
        visit: false,
        labels: quickLabels,
    });
    expect(
        filterQuickItems(items, "karsilastirma").map((item) => item.id),
    ).toEqual(["section-comparison"]);
    expect(
        filterQuickItems(items, "hata maliyeti").map((item) => item.id),
    ).toEqual(["section-error-cost"]);
});

test("buildQuickItems merges activePlant latest revision when /sites/ is stale", () => {
    const staleLicensed = siteWith({ id: 11, licenceKind: "licensed" });
    const savedUnlicensed = plant(1, {
        id: 111,
        name: "Plant 11",
        current_configuration: { id: 31 } as Plant["current_configuration"],
        regime: {
            revision: 2,
            rows: [{ state: "current", licence_kind: "unlicensed" }],
        } as unknown as Plant["regime"],
        capacity: staleLicensed.plant!.capacity,
    });

    const idsAfterSwitchToUnlicensed = buildQuickItems({
        tenant,
        tenants: [tenant],
        sites: [staleLicensed],
        activePlant: { siteId: 11, plant: savedUnlicensed },
        pathname: "/app/w/1/plants/11/settings/",
        canManage: true,
        visit: false,
        labels: quickLabels,
    })
        .filter((item) => item.group === "sections")
        .map((item) => item.id);

    expect(idsAfterSwitchToUnlicensed).toContain("section-comparison");
    expect(idsAfterSwitchToUnlicensed).not.toContain("section-error-cost");

    // Reverse transition: stale unlicensed server record, newer saved licensed record.
    const staleUnlicensed = siteWith({ id: 12, licenceKind: "unlicensed" });
    const savedLicensed = plant(1, {
        id: 112,
        name: "Plant 12",
        current_configuration: { id: 31 } as Plant["current_configuration"],
        regime: {
            revision: 2,
            rows: [{ state: "current", licence_kind: "licensed" }],
        } as unknown as Plant["regime"],
        capacity: staleUnlicensed.plant!.capacity,
    });

    const idsAfterSwitchToLicensed = buildQuickItems({
        tenant,
        tenants: [tenant],
        sites: [staleUnlicensed],
        activePlant: { siteId: 12, plant: savedLicensed },
        pathname: "/app/w/1/plants/12/settings/",
        canManage: true,
        visit: false,
        labels: quickLabels,
    })
        .filter((item) => item.group === "sections")
        .map((item) => item.id);

    expect(idsAfterSwitchToLicensed).toContain("section-error-cost");

    // Different siteId in activePlant must never override another site.
    const idsOtherSite = buildQuickItems({
        tenant,
        tenants: [tenant],
        sites: [staleLicensed],
        activePlant: { siteId: 99, plant: savedUnlicensed },
        pathname: "/app/w/1/plants/11/settings/",
        canManage: true,
        visit: false,
        labels: quickLabels,
    })
        .filter((item) => item.group === "sections")
        .map((item) => item.id);

    expect(idsOtherSite).toContain("section-error-cost");
});
