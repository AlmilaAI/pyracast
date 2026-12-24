import { expect, test } from "@playwright/test";
import { balanceGroupPeriodLabel } from "../src/features/plant/workspace/balance-group-period";
import {
    endsBeforeFromLastDay,
    lastDayFromEndsBefore,
} from "../src/features/plant/workspace/balance-group-input";

test("inclusive last day converts to and from exclusive ends_before across month and year boundaries", () => {
    expect(lastDayFromEndsBefore(null)).toBe("");
    expect(lastDayFromEndsBefore("2026-07-01")).toBe("2026-06-30");
    expect(lastDayFromEndsBefore("2027-01-01")).toBe("2026-12-31");
    expect(lastDayFromEndsBefore("2028-03-01")).toBe("2028-02-29");
    expect(lastDayFromEndsBefore("not-a-date")).toBe("not-a-date");

    expect(endsBeforeFromLastDay("")).toBeNull();
    expect(endsBeforeFromLastDay("   ")).toBeNull();
    expect(endsBeforeFromLastDay("2026-06-30")).toBe("2026-07-01");
    expect(endsBeforeFromLastDay("2026-12-31")).toBe("2027-01-01");
    expect(endsBeforeFromLastDay("2028-02-29")).toBe("2028-03-01");
    expect(endsBeforeFromLastDay("2026-06-15")).toBe("2026-06-16");
    expect(endsBeforeFromLastDay("not-a-date")).toBe("not-a-date");
});

test("balanceGroupPeriodLabel formats single-day, range, ongoing and upcoming periods", () => {
    const t = (
        key: "periodRange" | "periodOngoing" | "periodUpcoming",
        values: Record<string, string>,
    ) => `${key}:${JSON.stringify(values)}`;
    expect(
        balanceGroupPeriodLabel(
            { starts_on: "2026-06-15", ends_before: "2026-06-16" },
            (d) => d,
            "2026-06-20",
            t,
        ),
    ).toBe("2026-06-15");
    expect(
        balanceGroupPeriodLabel(
            { starts_on: "2026-01-01", ends_before: "2026-07-01" },
            (d) => d,
            "2026-06-20",
            t,
        ),
    ).toBe('periodRange:{"start":"2026-01-01","end":"2026-06-30"}');
    expect(
        balanceGroupPeriodLabel(
            { starts_on: "2026-01-01", ends_before: null },
            (d) => d,
            "2026-06-20",
            t,
        ),
    ).toBe('periodOngoing:{"start":"2026-01-01"}');
    expect(
        balanceGroupPeriodLabel(
            { starts_on: "2026-07-01", ends_before: null },
            (d) => d,
            "2026-06-20",
            t,
        ),
    ).toBe('periodUpcoming:{"start":"2026-07-01"}');
});
// trial
