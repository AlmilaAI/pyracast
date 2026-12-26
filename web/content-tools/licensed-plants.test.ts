import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import plants from "../src/features/public-site/licensed-plants.json" with { type: "json" };
import { generateLicensedPlants, output } from "./licensed-plants";

await test("the public plant list matches the known plants source", () => {
    assert.equal(
        readFileSync(output, "utf8"),
        generateLicensedPlants(),
        "Regenerate the list using docs/flows/public-site.md.",
    );
    for (const plant of plants) {
        assert.deepEqual(Object.keys(plant).sort(), [
            "eic",
            "name",
            "province",
        ]);
    }
});
