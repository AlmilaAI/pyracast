import { expect, test } from "@playwright/test";
import {
    binnedAt,
    canonicalCoordinate,
    coordinatePair,
    coordinatePattern,
    coordinateValue,
    pastedCoordinate,
    type CoordinateAxis,
    sameLocation,
} from "../src/features/portfolio/site-location";
import {
    onboardingSteps,
    refusalTarget,
    unplacedFields,
} from "../src/features/portfolio/onboarding-steps";
import { matchesSearch } from "../src/features/portfolio/portfolio-search";
import { coordinatePastes } from "./support/coordinate-pastes";
import coordinateRows from "./support/coordinate-values.json";

// The console's form is held to the same table (tests/test_admin_plant_console.py). Spaces around
// a value are ignored on both sides: a value copied from a sheet often carries one.
const coordinateValues = coordinateRows.map((row) => ({
    ...row,
    axis: coordinateAxis(row.axis),
}));

function coordinateAxis(name: string): CoordinateAxis {
    if (name === "latitude" || name === "longitude") return name;
    throw new Error(`${name} is no coordinate axis`);
}

test("a pasted text fills both coordinates only when it is a pair of coordinates in range", () => {
    for (const paste of coordinatePastes)
        expect(coordinatePair(paste.text), paste.text).toEqual(
            "pair" in paste ? paste.pair : null,
        );
});

test("a pasted text that is no pair is one coordinate or refused by its axis", () => {
    for (const paste of coordinatePastes) {
        if ("pair" in paste) continue;
        const single = "single" in paste ? paste.single : null;
        expect(pastedCoordinate("latitude", paste.text), paste.text).toBe(
            single,
        );
        expect(pastedCoordinate("longitude", paste.text), paste.text).toBe(
            "longitude" in paste ? paste.longitude : single,
        );
    }
});

test("a field value has at most six decimal places and retains the axis boundaries", () => {
    expect(coordinateValue("longitude", "179,9999999")).toBeNaN();
    expect(coordinateValue("latitude", "-0.1234567")).toBeNaN();
    expect(coordinateValue("latitude", "90.000000")).toBe(90);
    expect(coordinateValue("longitude", "-180,000000")).toBe(-180);
});

test("a single coordinate with one decimal comma or point is that number", () => {
    for (const { axis, text, value } of coordinateValues)
        if (value !== undefined)
            expect(coordinateValue(axis, text), text).toBe(value);
});

test("a coordinate that is not one plain number in range is refused", () => {
    for (const { axis, text, reason } of coordinateValues)
        if (reason !== undefined)
            expect(coordinateValue(axis, text), text).toBeNaN();
});

test("the coordinate field's pattern accepts exactly the values the rule accepts", () => {
    for (const { axis, text } of coordinateValues) {
        // Browsers compile a pattern attribute whole, with the v flag.
        const field = new RegExp(`^(?:${coordinatePattern(axis)})$`, "v");
        expect(field.test(text), text).toBe(
            !Number.isNaN(coordinateValue(axis, text)),
        );
    }
});

test("coordinates are rounded as the server stores them, half away from zero at six decimals", () => {
    expect(canonicalCoordinate(40.0000005)).toBe(40.000001);
    expect(canonicalCoordinate(-40.0000005)).toBe(-40.000001);
    expect(canonicalCoordinate(40.0000004999)).toBe(40);
    expect(canonicalCoordinate(36.1234567)).toBe(36.123457);
    expect(canonicalCoordinate(1e-7)).toBe(0);
    expect(canonicalCoordinate(5e-7)).toBe(0.000001);
    expect(canonicalCoordinate(-180)).toBe(-180);
});

test("a location matches a stored one when both round to the same stored value", () => {
    const stored = { latitude: 36.123457, longitude: 30.7 };
    expect(
        sameLocation(stored, { latitude: 36.1234567, longitude: 30.7 }),
    ).toBe(true);
    expect(sameLocation(stored, { latitude: 36.12346, longitude: 30.7 })).toBe(
        false,
    );
    expect(
        sameLocation(stored, { latitude: 36.123457, longitude: 30.71 }),
    ).toBe(false);
    expect(
        sameLocation(
            { latitude: 40.000001, longitude: 30 },
            { latitude: 40.0000005, longitude: 30 },
        ),
    ).toBe(true);
    expect(
        sameLocation(
            { latitude: 40, longitude: 30 },
            { latitude: 40.0000005, longitude: 30 },
        ),
    ).toBe(false);
});

test("the bin offers the most recently deleted restorable plant at the place and counts the others", () => {
    const row = (id: number, deleted_at: string, blocked = false) => ({
        id,
        latitude: 37,
        longitude: 31,
        deleted_at,
        restore_blocker: blocked ? ("trash_retention_expired" as const) : null,
    });
    const older = row(1, "2026-11-01T00:00:00Z");
    const newer = row(2, "2026-11-20T00:00:00Z");
    const expired = row(3, "2026-11-21T00:00:00Z", true);
    const elsewhere = { ...row(4, "2026-11-21T00:00:00Z"), latitude: 38 };
    const place = { latitude: 37, longitude: 31 };
    expect(binnedAt([older, newer, expired, elsewhere], place)).toEqual({
        row: newer,
        others: 2,
    });
    expect(binnedAt([older], place)).toEqual({ row: older, others: 0 });
    expect(binnedAt([expired, elsewhere], place)).toBeNull();
});

test("a refused field opens the earliest step that holds one and focuses its first refused field", () => {
    expect(onboardingSteps(false)).toEqual(["location", "plant"]);
    expect(onboardingSteps(true)).toEqual(["plant"]);
    expect(refusalTarget(["latitude"], false)).toEqual({
        step: 0,
        field: "latitude",
    });
    expect(refusalTarget(["dc_capacity_mw", "latitude"], false)).toEqual({
        step: 0,
        field: "latitude",
    });
    expect(refusalTarget(["longitude", "latitude"], false)).toEqual({
        step: 0,
        field: "latitude",
    });
    expect(refusalTarget(["name"], false)).toEqual({ step: 0, field: "name" });
    expect(refusalTarget(["name"], true)).toEqual({ step: 0, field: "name" });
    expect(refusalTarget(["export_limit_mw"], false)).toEqual({
        step: 1,
        field: "export_limit_mw",
    });
    expect(refusalTarget(["export_limit_mw"], true)).toEqual({
        step: 0,
        field: "export_limit_mw",
    });
    expect(refusalTarget(["plant.serial", "export_limit_mw"], false)).toEqual({
        step: 1,
        field: "export_limit_mw",
    });
    expect(refusalTarget(["plant.serial"], false)).toBeNull();
    expect(refusalTarget(["latitude"], true)).toBeNull();
    expect(refusalTarget([], false)).toBeNull();
});

test("a refused field no step holds is left for the general message", () => {
    expect(
        unplacedFields(
            {
                "plant.serial": "Unknown serial.",
                latitude: "Check the latitude.",
            },
            false,
            "Check the values.",
        ),
    ).toEqual([["plant.serial", "Unknown serial."]]);
    expect(
        unplacedFields(
            { latitude: "Out of range." },
            true,
            "Check the values.",
        ),
    ).toEqual([["latitude", "Out of range."]]);
    expect(
        unplacedFields({ latitude: "Check the latitude." }, false, "Check."),
    ).toEqual([]);
});

test("a refused field's message that repeats the general message is left out, others keep their field", () => {
    expect(
        unplacedFields(
            { "plant.serial": "Unknown serial." },
            false,
            "Unknown serial.",
        ),
    ).toEqual([]);
    expect(
        unplacedFields(
            { "plant.serial": "Unknown.", "plant.model": "Unknown." },
            false,
            "Check the values.",
        ),
    ).toEqual([
        ["plant.serial", "Unknown."],
        ["plant.model", "Unknown."],
    ]);
});

test("the portfolio search reads only what a card shows", () => {
    const site = {
        name: "Old location label",
        timezone: "Europe/Istanbul",
        plant: { name: "East array" },
    };
    expect(matchesSearch(site, "east", "en")).toBe(true);
    expect(matchesSearch(site, "istanbul", "en")).toBe(true);
    expect(matchesSearch(site, "old location", "en")).toBe(false);
    expect(matchesSearch({ ...site, plant: null }, "old location", "en")).toBe(
        true,
    );
    expect(matchesSearch(site, "İSTANBUL", "tr")).toBe(true);
});

test("five-screen registration steps follow where, mount, licence, size, review and target refused fields", () => {
    expect(onboardingSteps(false)).toEqual([
        "where",
        "mount",
        "licence",
        "size",
        "review",
    ]);
    expect(onboardingSteps(true)).toEqual([
        "mount",
        "licence",
        "size",
        "review",
    ]);
    expect(refusalTarget(["latitude"], false)).toEqual({
        step: 0,
        field: "latitude",
    });
    expect(refusalTarget(["mount_card"], false)).toEqual({
        step: 1,
        field: "mount_card",
    });
    expect(refusalTarget(["seller_other"], false)).toEqual({
        step: 2,
        field: "seller_other",
    });
    expect(refusalTarget(["dc_capacity_mw"], false)).toEqual({
        step: 3,
        field: "dc_capacity_mw",
    });
    expect(refusalTarget(["array_overrides"], false)).toEqual({
        step: 4,
        field: "array_overrides",
    });
    expect(refusalTarget(["name"], true)).toEqual({
        step: 0,
        field: "name",
    });
    expect(refusalTarget(["permitted_power_mw"], true)).toEqual({
        step: 2,
        field: "permitted_power_mw",
    });
});
