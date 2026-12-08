import { expect, test } from "@playwright/test";
import { checkEic, outsideMarket } from "../src/features/portfolio/eic";
import cases from "./support/eic-cases.json";

for (const { entered, code, outsideMarket: outside, why } of cases.filter(
    (shared) => shared.result === "accepted",
)) {
    test(`a plant code is accepted: ${why}`, () => {
        expect(checkEic(entered)).toEqual({ kind: "accepted", code });
        expect(outsideMarket(code ?? "")).toBe(outside);
    });
}

for (const { entered, result, why } of cases.filter(
    (shared) => shared.result !== "accepted",
)) {
    test(`a plant code is refused: ${why}`, () => {
        expect(checkEic(entered)).toEqual({ kind: "refused", reason: result });
    });
}
