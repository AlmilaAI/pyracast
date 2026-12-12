import { createTranslator } from "next-intl";
import { messages } from "../src/i18n/messages";
import { expect, test } from "./support/test";

type Orientation =
    { kind: "facing"; azimuth: number } | { kind: "axis"; azimuth: number };

async function formatFor(locale: "en" | "tr") {
    const { formatLayoutDirection } =
        await import("../src/features/plant/workspace/layout-direction");
    const t = createTranslator({
        locale,
        messages: messages[locale],
        namespace: "PlantLayout",
    });
    return (orientation: Orientation) =>
        formatLayoutDirection(orientation, locale, (key, values) =>
            t(key as never, values as never),
        );
}

test("formats all eight compass points and 360 wrap in English and Turkish", async () => {
    const en = await formatFor("en");
    const tr = await formatFor("tr");
    const cases: [number, string, string][] = [
        [0, "facing north", "kuzeye dönük"],
        [45, "facing northeast", "kuzeydoğuya dönük"],
        [90, "facing east", "doğuya dönük"],
        [135, "facing southeast", "güneydoğuya dönük"],
        [180, "facing south", "güneye dönük"],
        [225, "facing southwest", "güneybatıya dönük"],
        [270, "facing west", "batıya dönük"],
        [315, "facing northwest", "kuzeybatıya dönük"],
        [360, "facing north", "kuzeye dönük"],
    ];
    for (const [azimuth, expectedEn, expectedTr] of cases) {
        expect(en({ kind: "facing", azimuth }), `en ${azimuth}`).toBe(
            expectedEn,
        );
        expect(tr({ kind: "facing", azimuth }), `tr ${azimuth}`).toBe(
            expectedTr,
        );
    }
});

test("formats fixed directions between compass points as nearest point and deviation in words", async () => {
    const en = await formatFor("en");
    const tr = await formatFor("tr");
    const cases: [number, string, string][] = [
        [200, "facing south, 20° toward west", "güneye dönük, 20° batıya"],
        [
            210,
            "facing southwest, 15° toward south",
            "güneybatıya dönük, 15° güneye",
        ],
        [160, "facing south, 20° toward east", "güneye dönük, 20° doğuya"],
        [350, "facing north, 10° toward west", "kuzeye dönük, 10° batıya"],
        [10, "facing north, 10° toward east", "kuzeye dönük, 10° doğuya"],
        [
            60,
            "facing northeast, 15° toward east",
            "kuzeydoğuya dönük, 15° doğuya",
        ],
        [
            202.5,
            "facing south, 22.5° toward west",
            "güneye dönük, 22,5° batıya",
        ],
    ];
    for (const [azimuth, expectedEn, expectedTr] of cases) {
        expect(en({ kind: "facing", azimuth }), `en ${azimuth}`).toBe(
            expectedEn,
        );
        expect(tr({ kind: "facing", azimuth }), `tr ${azimuth}`).toBe(
            expectedTr,
        );
    }
});

test("formats tracker axis as north-south for 0 or 180 and from north otherwise", async () => {
    const en = await formatFor("en");
    const tr = await formatFor("tr");
    const cases: [number, string, string][] = [
        [0, "north-south", "kuzey-güney"],
        [180, "north-south", "kuzey-güney"],
        [360, "north-south", "kuzey-güney"],
        [15, "15° from north", "kuzeyden 15°"],
        [90, "90° from north", "kuzeyden 90°"],
        [12.5, "12.5° from north", "kuzeyden 12,5°"],
    ];
    for (const [azimuth, expectedEn, expectedTr] of cases) {
        expect(en({ kind: "axis", azimuth }), `en ${azimuth}`).toBe(expectedEn);
        expect(tr({ kind: "axis", azimuth }), `tr ${azimuth}`).toBe(expectedTr);
    }
});
