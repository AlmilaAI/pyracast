import { readFile } from "node:fs/promises";
import { expect, test } from "./support/test";
import { mockApi, region } from "./support/workspace";
import { nativeProductionHistory } from "./support/native-production";

test("an empty production day offers no CSV download", async ({ page }) => {
    await page.clock.setFixedTime(new Date("2026-01-08T09:00:00Z"));
    await mockApi(page);
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(
        page.getByText("No production values for this day.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Download CSV" }),
    ).toHaveCount(0);
});

test("a production day with values downloads its recorded rows without fabricating empty intervals", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-01-08T09:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/production/?**", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-01-07", region.timezone, [
                {
                    starts_at: "2026-01-07T06:00:00Z",
                    ends_at: "2026-01-07T07:00:00Z",
                    observation: {
                        id: 1,
                        configuration_id: 31,
                        measurement_basis: "net_export",
                        starts_at: "2026-01-07T06:00:00Z",
                        ends_at: "2026-01-07T07:00:00Z",
                        energy_mwh: 2.5,
                        quality: "valid",
                        source: "meter",
                        created_at: "2026-01-08T08:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                    revision_id: 1,
                    can_revert: true,
                    effective: {
                        energy_mwh: 2.5,
                        quality: "valid",
                        source: "meter",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                },
                {
                    starts_at: "2026-01-07T07:00:00Z",
                    ends_at: "2026-01-07T08:00:00Z",
                    effective: null,
                },
            ]),
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download CSV" }).click();
    const file = await download;
    expect(file.suggestedFilename()).toBe(
        "pyracast-east-array-2026-01-07-actual-production.csv",
    );
    const text = await readFile(await file.path(), "utf8");
    expect(text.replace(/^\uFEFF/, "").split("\r\n")).toEqual([
        '"Start","End","Actual (MWh)","Status","Source"',
        '"2026-01-07T09:00:00+03:00","2026-01-07T10:00:00+03:00",2.5,"Normal","meter"',
        "",
    ]);
});
