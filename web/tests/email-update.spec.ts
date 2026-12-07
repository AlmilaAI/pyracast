import { expect, test } from "@playwright/test";
import { sendsPreviousDay } from "../src/features/plant/email-update";
import cases from "./support/email-update-cases.json";

for (const { send, previous } of cases) {
    test(`the ${send} email uses yesterday's forecast only before the morning update`, () => {
        expect(sendsPreviousDay(send, "08:40")).toBe(previous);
    });
}
