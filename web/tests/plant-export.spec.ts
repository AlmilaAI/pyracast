import { expect, test } from "./support/test";
import { mockApi, paged } from "./support/workspace";
import { XLSX } from "../src/lib/export-file";
import {
    presetRange,
    validateCustomRange,
} from "../src/features/plant/plant-export-range";

test("export preset ranges and custom range validation follow calendar bounds", () => {
    expect(presetRange("this_month", "2026-03-15")).toEqual({
        start: "2026-03-01",
        end: "2026-03-15",
    });
    expect(presetRange("last_month", "2026-03-15")).toEqual({
        start: "2026-02-01",
        end: "2026-02-28",
    });
    expect(presetRange("last_month", "2026-01-05")).toEqual({
        start: "2025-12-01",
        end: "2025-12-31",
    });
    expect(presetRange("this_year", "2026-03-15")).toEqual({
        start: "2026-01-01",
        end: "2026-03-15",
    });
    expect(presetRange("everything", "2026-03-15")).toBeUndefined();
    expect(
        validateCustomRange(
            { start: "2026-03-10", end: "2026-03-05" },
            "2026-03-15",
        ),
    ).toEqual({ field: "end", message: "endBeforeStart" });
    expect(
        validateCustomRange(
            { start: "2010-01-01", end: "2025-01-01" },
            "2026-03-15",
        ),
    ).toEqual({ field: "end", message: "overTenYears" });
});

test("plant export dialog works at 390 px across ranges and sends server requests", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    await page.route("**/plants/21/outages/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    const requested: string[] = [];
    await page.route("**/plants/21/export/**", (route) => {
        requested.push(route.request().url());
        return route.fulfill({
            status: 200,
            contentType: XLSX,
            headers: {
                "Content-Disposition":
                    'attachment; filename="pyracast-w1-sunfield-p11-east-array-data.xlsx"',
            },
            body: Buffer.from("PK\x03\x04"),
        });
    });

    await page.goto("/app/w/1/plants/11/forecast/");
    const trigger = page.getByRole("button", {
        name: "Export data",
        exact: true,
    });
    await expect(trigger).toBeVisible();
    // No horizontal overflow at 390 px.
    const pageOverflow = await page.evaluate(
        () =>
            document.documentElement.scrollWidth >
            document.documentElement.clientWidth,
    );
    expect(pageOverflow).toBe(false);

    await trigger.click();
    const dialog = page.getByRole("dialog", { name: "Export plant data" });
    await expect(dialog).toBeVisible();

    const box = await dialog.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.width).toBeLessThanOrEqual(390);
    expect(box!.x).toBeGreaterThanOrEqual(0);

    // Choose Everything -> requests /export/ without date query params.
    await dialog.getByLabel("Everything", { exact: true }).check();
    const [allDownload] = await Promise.all([
        page.waitForEvent("download"),
        dialog.getByRole("button", { name: "Download Excel" }).click(),
    ]);
    expect(allDownload.suggestedFilename()).toBe(
        "pyracast-w1-sunfield-p11-east-array-data.xlsx",
    );
    expect(new URL(requested[0]!).search).toBe("");

    // Choose Own dates -> validates invalid order, then downloads valid range.
    await dialog.getByLabel("Own dates", { exact: true }).check();
    await dialog.getByLabel("Start date").fill("2026-06-15");
    await dialog.getByLabel("End date").fill("2026-06-01");
    await dialog.getByRole("button", { name: "Download Excel" }).click();
    await expect(dialog.getByRole("alert")).toHaveText(
        "End date must be on or after start date.",
    );

    await dialog.getByLabel("Start date").fill("2026-06-01");
    await dialog.getByLabel("End date").fill("2026-06-30");
    await Promise.all([
        page.waitForEvent("download"),
        dialog.getByRole("button", { name: "Download Excel" }).click(),
    ]);
    const customUrl = new URL(requested[1]!);
    expect(customUrl.searchParams.get("start_date")).toBe("2026-06-01");
    expect(customUrl.searchParams.get("end_date")).toBe("2026-06-30");

    await dialog.getByRole("button", { name: "Close" }).click();
    await expect(dialog).toBeHidden();
});
