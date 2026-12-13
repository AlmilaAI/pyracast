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
    kwThousandsDotDigits,
    onboardingSteps,
    otherUnitPower,
    powerToMw,
    refusalTarget,
    unplacedFields,
} from "../src/features/portfolio/onboarding-steps";
import { decimalValue } from "../src/features/portfolio/decimal";
import {
    ambiguousThousandsDot,
    otherUnitEquivalent,
    scaleDecimal,
    unscaleDecimal,
} from "../src/lib/format/number";
import {
    clearCreatedPlantArrivalFor,
    consumeCreatedPlantArrival,
    discardAbandonedPlantArrival,
    markCreatedPlantArrival,
} from "../src/features/portfolio/power-unit-memory";
import { resolveForecastNotice } from "../src/features/plant/forecast-notice";
import { pendingRefusalReasons } from "../src/features/plant/pending-refusals";
import {
    REGISTRATION_ANSWER_ROW_ORDER,
    REGISTRATION_ASSUMED_ROW_ORDER,
    capitalizeValue,
    registrationRowLabels,
    type RegistrationSummaryRowKey,
} from "../src/features/portfolio/registration-summary-rows";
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
    expect(refusalTarget(["unknown_field"], false)).toBeNull();
});

test("power parsing, thousands-dot detection, and decimalValue reject thousands dots and invalid numbers", () => {
    expect(decimalValue("  ")).toBeUndefined();
    expect(decimalValue("12,5")).toBe(12.5);
    expect(decimalValue("1e999")).toBeNaN();
    expect(decimalValue("abc")).toBeNaN();

    expect(powerToMw("", "kW")).toBeUndefined();
    expect(powerToMw("1.200", "kW")).toBeNaN();
    expect(powerToMw("0", "MW")).toBeNaN();
    expect(powerToMw("1200", "kW")).toBe(1.2);
    expect(powerToMw("1.2", "MW")).toBe(1.2);

    expect(kwThousandsDotDigits("1.200", "kW")).toBe("1200");
    expect(kwThousandsDotDigits("2.500", "kW")).toBe("2500");
    expect(kwThousandsDotDigits("1.200.000", "kW")).toBe("1200000");
    expect(kwThousandsDotDigits("1.200", "MW")).toBeNull();
    expect(kwThousandsDotDigits("1200", "kW")).toBeNull();
    expect(kwThousandsDotDigits("0.000", "kW")).toBeNull();
    expect(kwThousandsDotDigits("-1.200", "kW")).toBeNull();
    expect(kwThousandsDotDigits("abc.123", "kW")).toBeNull();
});

test("pendingRefusalReasons collects simultaneous refusals only when the server returned a primary reason", () => {
    const baseRow = {
        entry: 1,
        first_day: "2025-10-01",
        export_limit_mw: null,
        dc_capacity_mw: 1.2,
        inverter_capacity_mw: null,
        inverter_station_count: null,
        state: "current" as const,
        arrays: [
            {
                position: 1,
                dc_share: "1.000000",
                placement: "roof" as const,
                mount: "fixed" as const,
                tilt: 10,
                azimuth: 180,
                axis_azimuth: null,
                gcr: null,
                max_angle: null,
                backtrack: null,
                other_description: "",
                bifacial: null,
                bifaciality: null,
                gamma_pdc: -0.0035,
                thermal_class: "semi_integrated" as const,
                field_sources: { azimuth: "assumed" as const },
            },
        ],
        stations: [],
        storage: {
            present: true,
            power_mw: null,
            energy_mwh: null,
            coupling: null,
            charges_from_grid: null,
            in_licence: null,
            in_market_unit: null,
        },
        other_generation: {
            present: true,
            kind: "",
            power_mw: null,
            in_licence: null,
            in_market_unit: null,
        },
        field_sources: {},
    };
    expect(pendingRefusalReasons(null, baseRow, "net_export")).toEqual([]);
    expect(
        pendingRefusalReasons("unsupported_mounting", undefined, undefined),
    ).toEqual(["unsupported_mounting"]);
    expect(
        pendingRefusalReasons("unsupported_mounting", baseRow, "net_export"),
    ).toEqual([
        "unsupported_mounting",
        "undeclared_array_direction",
        "unsupported_export_limit",
        "unsupported_site_equipment",
    ]);
    expect(
        pendingRefusalReasons(
            "unsupported_mounting",
            { ...baseRow, export_limit_mw: 0 },
            "ac_generation",
        ),
    ).toEqual([
        "unsupported_mounting",
        "undeclared_array_direction",
        "missing_inverter_capacity",
        "unsupported_export_limit",
        "unsupported_site_equipment",
    ]);
    expect(
        pendingRefusalReasons(
            "unsupported_export_limit",
            {
                ...baseRow,
                inverter_capacity_mw: 2,
                export_limit_mw: 1,
                storage: { ...baseRow.storage, coupling: "ac" as const },
                arrays: [{ ...baseRow.arrays[0]!, field_sources: {} }],
            },
            "ac_generation",
        ),
    ).toEqual(["unsupported_export_limit"]);
});

test("resolveForecastNotice selects the licence-specific and write-aware unknown export limit key", () => {
    expect(
        resolveForecastNotice({
            reason: "unsupported_export_limit",
            exportLimitMw: null,
            measurementBasis: "net_export",
            canWrite: true,
            context: "registration",
            licenceKind: "licensed",
        }),
    ).toEqual({
        namespace: "PlantOnboarding",
        key: "unknownPowerNotice",
        pending: true,
        field: "licensed",
    });
    expect(
        resolveForecastNotice({
            reason: "unsupported_export_limit",
            exportLimitMw: null,
            measurementBasis: "net_export",
            canWrite: true,
            context: "registration",
            licenceKind: "unlicensed",
        }),
    ).toEqual({
        namespace: "PlantOnboarding",
        key: "unknownPowerNotice",
        pending: true,
        field: "unlicensed",
    });
    expect(
        resolveForecastNotice({
            reason: "unsupported_export_limit",
            exportLimitMw: null,
            measurementBasis: "net_export",
            canWrite: false,
            context: "registration",
            licenceKind: "unlicensed",
        }),
    ).toEqual({
        namespace: "PlantOnboarding",
        key: "unknownPowerNotice",
        pending: false,
        field: "unlicensed",
    });
    expect(
        resolveForecastNotice({
            reason: "unsupported_export_limit",
            exportLimitMw: null,
            measurementBasis: "net_export",
            canWrite: true,
            context: "settings",
            licenceKind: null,
        }),
    ).toEqual({
        namespace: "PlantConfiguration",
        key: "forecastNotice.unknown_export_limit_settings",
    });
    expect(
        resolveForecastNotice({
            reason: "unsupported_export_limit",
            exportLimitMw: null,
            measurementBasis: "net_export",
            canWrite: false,
            context: "settings",
            licenceKind: null,
        }),
    ).toEqual({
        namespace: "PlantConfiguration",
        key: "forecastNotice.unknown_export_limit_readonly",
    });
    for (const basis of ["ac_generation", null] as const) {
        for (const context of ["settings", "registration"] as const) {
            for (const canWrite of [true, false]) {
                expect(
                    resolveForecastNotice({
                        reason: "unsupported_export_limit",
                        exportLimitMw: null,
                        measurementBasis: basis,
                        canWrite,
                        context,
                        licenceKind: "unlicensed_own_site",
                    }),
                ).toEqual({
                    namespace: "PlantConfiguration",
                    key: "forecastNotice.unsupported_export_limit",
                });
            }
        }
    }
    expect(
        resolveForecastNotice({
            reason: "missing_inverter_capacity",
            exportLimitMw: null,
            measurementBasis: "ac_generation",
            canWrite: true,
            context: "registration",
            licenceKind: "unlicensed_own_site",
        }),
    ).toEqual({
        namespace: "PlantOnboarding",
        key: "unknownPowerNotice",
        pending: true,
        field: "both",
    });
    expect(
        resolveForecastNotice({
            reason: "missing_inverter_capacity",
            exportLimitMw: 0,
            measurementBasis: "ac_generation",
            canWrite: true,
            context: "registration",
            licenceKind: "unlicensed_own_site",
        }),
    ).toEqual({
        namespace: "PlantOnboarding",
        key: "unknownPowerNotice",
        pending: true,
        field: "inverter",
    });
    expect(
        resolveForecastNotice({
            reason: "missing_inverter_capacity",
            exportLimitMw: null,
            measurementBasis: "ac_generation",
            canWrite: false,
            context: "registration",
            licenceKind: "unlicensed_own_site",
        }),
    ).toEqual({
        namespace: "PlantOnboarding",
        key: "unknownPowerNotice",
        pending: false,
        field: "agreement",
    });
});

test("created-plant arrival is consumed once on forecast, discarded on non-landing sections and routes, and cleared only for matching refusal", () => {
    expect(consumeCreatedPlantArrival(1, 901, "forecast")).toBe(false);
    markCreatedPlantArrival(1, 901);
    expect(consumeCreatedPlantArrival(1, 902, "forecast")).toBe(false);
    expect(consumeCreatedPlantArrival(2, 901, "forecast")).toBe(false);
    expect(consumeCreatedPlantArrival(1, 901, "forecast")).toBe(true);
    expect(consumeCreatedPlantArrival(1, 901, "forecast")).toBe(false);

    for (const section of ["settings", "production", "outages"] as const) {
        markCreatedPlantArrival(1, 903);
        expect(consumeCreatedPlantArrival(1, 903, section)).toBe(false);
        expect(consumeCreatedPlantArrival(1, 903, "forecast")).toBe(false);
    }

    markCreatedPlantArrival(1, 901);
    clearCreatedPlantArrivalFor(1, 901);
    expect(consumeCreatedPlantArrival(1, 901, "forecast")).toBe(false);

    markCreatedPlantArrival(1, 905);
    clearCreatedPlantArrivalFor(1, 901);
    expect(consumeCreatedPlantArrival(1, 905, "forecast")).toBe(true);

    for (const kept of [
        "/app/w/1/plants/904/",
        "/app/w/1/plants/904",
        "/app/w/1/plants/904/forecast/",
        "/app/w/1/plants/904/forecast",
    ]) {
        markCreatedPlantArrival(1, 904);
        discardAbandonedPlantArrival(kept);
        expect(consumeCreatedPlantArrival(1, 904, "forecast")).toBe(true);
    }
    for (const nonLanding of [
        "/app/w/1/",
        "/app/w/1/inbox/",
        "/app/w/1/plants/905/forecast/",
        "/app/w/2/plants/904/forecast/",
        "/app/w/1/plants/904/settings/",
    ]) {
        markCreatedPlantArrival(1, 904);
        discardAbandonedPlantArrival(nonLanding);
        expect(consumeCreatedPlantArrival(1, 904, "forecast")).toBe(false);
    }
});

test("otherUnitPower converts valid power figures to the complementary unit and rejects invalid forms", () => {
    expect(otherUnitPower("900", "MW")).toEqual({
        value: 900000,
        unit: "kW",
    });
    expect(otherUnitPower("800", "kW")).toEqual({
        value: 0.8,
        unit: "MW",
    });
    expect(otherUnitPower("0,8", "MW")).toEqual({
        value: 800,
        unit: "kW",
    });
    expect(otherUnitPower("", "MW")).toBeNull();
    expect(otherUnitPower("0", "MW")).toBeNull();
    expect(otherUnitPower("-5", "MW")).toBeNull();
    expect(otherUnitPower("1.200", "kW")).toBeNull();
});

test("registration summary row order and labels share one canonical definition", () => {
    expect(REGISTRATION_ANSWER_ROW_ORDER).toEqual([
        "location",
        "mount",
        "licence",
        "dc_power",
        "permitted_power",
        "surplus",
        "production_start",
        "equipment",
    ]);
    expect(REGISTRATION_ASSUMED_ROW_ORDER).toEqual([
        "measurement_point",
        "seller",
        "grid_level",
        "inverter_capacity",
        "export_limit",
        "east_west_share",
    ]);

    const onboarding = (key: string) => `onboarding:${key}`;
    const config = (key: string) => `config:${key}`;
    const layout = (key: string) => `layout:${key}`;

    const licensed = registrationRowLabels(
        onboarding,
        config,
        layout,
        "licensed",
    );
    const unlicensed = registrationRowLabels(
        onboarding,
        config,
        layout,
        "unlicensed_own_site",
    );
    const fallback = registrationRowLabels(onboarding, config, layout, null);

    expect(licensed.permitted_power).toBe("onboarding:licensedPowerQuestion");
    expect(unlicensed.permitted_power).toBe(
        "onboarding:unlicensedPowerQuestion",
    );
    expect(fallback.permitted_power).toBe("onboarding:exportLimitLabel");
    expect(licensed.production_start).toBe("config:productionStart");
    expect(licensed.measurement_point).toBe("config:measurementPoint");
    expect(licensed.inverter_capacity).toBe("layout:inverterCapacity");

    const allKeys: readonly RegistrationSummaryRowKey[] = [
        ...REGISTRATION_ANSWER_ROW_ORDER,
        ...REGISTRATION_ASSUMED_ROW_ORDER,
    ];
    expect(Object.keys(licensed)).toEqual(allKeys);
});

test("capitalizeValue respects locale casing rules including Turkish dotted i", () => {
    expect(capitalizeValue("", "en")).toBe("");
    expect(capitalizeValue("tilt 10°", "en")).toBe("Tilt 10°");
    expect(capitalizeValue("facing south", "en")).toBe("Facing south");
    expect(capitalizeValue("eğim 10°", "tr")).toBe("Eğim 10°");
    expect(capitalizeValue("güneye dönük", "tr")).toBe("Güneye dönük");
    expect(capitalizeValue("inverter", "tr")).toBe("İnverter");
    expect(capitalizeValue("inverter", "en")).toBe("Inverter");
    expect(capitalizeValue("ışık", "tr")).toBe("Işık");
});

test("scaleDecimal and unscaleDecimal shift base-10 exponents without float drift", () => {
    expect(scaleDecimal(1.001, 1000)).toBe(1001);
    expect(scaleDecimal(1.005, 1000)).toBe(1005);
    expect(scaleDecimal(0.8, 1000)).toBe(800);
    expect(scaleDecimal(1.001, 1)).toBe(1.001);
    expect(scaleDecimal(0, 1000)).toBe(0);
    expect(unscaleDecimal(1234.56, 1000)).toBe(1.23456);
    expect(unscaleDecimal(19.99, 1000)).toBe(0.01999);
    expect(unscaleDecimal(800, 1000)).toBe(0.8);
    expect(unscaleDecimal(1234.56, 1)).toBe(1234.56);
    expect(unscaleDecimal(0, 1000)).toBe(0);
});

test("otherUnitEquivalent pairs kW/MW, kWp/MWp, kW AC/MW AC and kWh/MWh exactly", () => {
    expect(otherUnitEquivalent(800, "kWp")).toEqual({
        value: 0.8,
        unit: "MWp",
    });
    expect(otherUnitEquivalent(1.001, "MW")).toEqual({
        value: 1001,
        unit: "kW",
    });
    expect(otherUnitEquivalent(1234.56, "kWh")).toEqual({
        value: 1.23456,
        unit: "MWh",
    });
    expect(otherUnitEquivalent(19.99, "kW AC")).toEqual({
        value: 0.01999,
        unit: "MW AC",
    });
    expect(otherUnitEquivalent(1.005, "MWh")).toEqual({
        value: 1005,
        unit: "kWh",
    });
    expect(otherUnitEquivalent(0, "kWh")).toBeNull();
    expect(otherUnitEquivalent(null, "kW")).toBeNull();
});

test("ambiguousThousandsDot allows unchanged pre-filled and confirmed decimals while catching ambiguous kW/kWh dots", () => {
    expect(ambiguousThousandsDot("123.456", 1000, "123.456")).toBeNull();
    expect(ambiguousThousandsDot("123.457", 1000, "123.456")).toEqual({
        kind: "single_dot",
        typed: "123.457",
        whole: "123457",
        decimal: 123.457,
    });
    expect(
        ambiguousThousandsDot("123.457", 1000, "123.456", "123.457"),
    ).toBeNull();
    expect(ambiguousThousandsDot("1.200", 1000, "")).toEqual({
        kind: "single_dot",
        typed: "1.200",
        whole: "1200",
        decimal: 1.2,
    });
    expect(ambiguousThousandsDot("1.200.000", 1000, "")).toEqual({
        kind: "multi_dot",
        typed: "1.200.000",
        whole: "1200000",
    });
    expect(ambiguousThousandsDot("123,457", 1000, "123,456")).toBeNull();
    expect(
        ambiguousThousandsDot("123,457", 1000, "123,456", null, "tr"),
    ).toBeNull();
    expect(ambiguousThousandsDot("1,000", 1000, "", null, "en")).toEqual({
        kind: "single_comma",
        typed: "1,000",
        whole: "1000",
        decimal: 1,
    });
    expect(ambiguousThousandsDot("1,200", 1000, "", null, "en")).toEqual({
        kind: "single_comma",
        typed: "1,200",
        whole: "1200",
        decimal: 1.2,
    });
    expect(ambiguousThousandsDot("1,200", 1000, "", "1,200", "en")).toBeNull();
    expect(ambiguousThousandsDot("1,200,000", 1000, "", null, "en")).toEqual({
        kind: "multi_comma",
        typed: "1,200,000",
        whole: "1200000",
    });
    expect(ambiguousThousandsDot("1,000", 1, "", null, "en")).toEqual({
        kind: "single_comma",
        typed: "1,000",
        whole: "1000",
        decimal: 1,
    });
    expect(ambiguousThousandsDot("0.456", 1000, "")).toBeNull();
    expect(ambiguousThousandsDot("1.200", 1, "")).toBeNull();
});
