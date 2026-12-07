import { expect, test } from "@playwright/test";
import {
    mountingInput,
    meterPointInput,
} from "../src/features/portfolio/plant-configuration-fields";
import { qualityOf } from "../src/lib/production";

for (const value of [null, "unrecognized"]) {
    test(`the declaration requires a recognized mounting when its value is ${value}`, () => {
        const data = new FormData();
        if (value !== null) data.set("mounting_type", value);
        expect(() => mountingInput(data)).toThrow("Choose the panel mounting.");
    });
    test(`technical details require a recognized meter point when its value is ${value}`, () => {
        const data = new FormData();
        if (value !== null) data.set("measurement_basis", value);
        expect(() => meterPointInput(data)).toThrow("Choose the meter point.");
    });
}

test("only an absent observation receives the default production quality", () => {
    expect(qualityOf(null)).toBe("valid");
    expect(qualityOf(undefined)).toBe("valid");
    expect(qualityOf("invalid")).toBe("invalid");
    expect(() => qualityOf("unrecognized")).toThrow(
        "Unrecognized production quality.",
    );
});
