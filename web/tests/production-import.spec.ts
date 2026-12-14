import { test, expect } from "./support/test";
import { openPlant, serveProduction, signIn } from "./support/plant-screens";
import { unlicensed800KwUnits, licensed100MwUnits } from "./support/workspace";

for (const language of ["en", "tr"] as const) {
    for (const width of [390, 1280]) {
        test(`one review settles the file in ${language} at ${width}px`, async ({
            page,
        }) => {
            const tr = language === "tr";
            await page.setViewportSize({
                width,
                height: width === 390 ? 844 : 800,
            });
            await signIn(page, { language });
            await serveProduction(page, [{ can_edit: true }]);
            let status = "idle";
            let version = 1;
            const answers: unknown[] = [];
            const confirms: unknown[] = [];
            const refusals = {
                refused: 5,
                refused_by_reason: { exceeds_capacity: 2, unreadable_value: 3 },
            };
            const job = () => ({
                id: 42,
                status,
                review_version: version,
                file_name: "meter.xlsx",
                measurement_basis: "net_export",
                timezone: "Europe/Istanbul",
                interval_minutes: 15,
                file_unit: version === 1 ? "" : "kW",
                display_units:
                    width === 390 ? unlicensed800KwUnits : licensed100MwUnits,
                has_refused_csv: true,
                progress: {
                    days_done: 1,
                    days_total: 365,
                    written: 96,
                    ...refusals,
                },
                review: {
                    questions:
                        version === 1 ? ["column", "timestamp_edge"] : [],
                    column_options: ["Generation", "Temperature"].map(
                        (column) => ({
                            column,
                            unit_choices: ["kW", "kWh"],
                            inferred_unit: null,
                            example_producing_row: {
                                raw: "12:00",
                                start: "12:00–12:15",
                                end: "11:45–12:00",
                                value: "400",
                            },
                        }),
                    ),
                    capacity_min_mw: 0.8,
                    capacity_max_mw: 0.8,
                    writable: 96,
                    unchanged: 0,
                    displaced_meter: 2,
                    displaced_earlier_entered: 1,
                    ...refusals,
                    samples: [
                        {
                            raw: "400",
                            energy_mwh: 0.1,
                            start: "12:00",
                            end: "12:15",
                        },
                    ],
                    warnings: [],
                },
            });
            await page.route("**/production/imports/**", async (route) => {
                const request = route.request();
                if (request.url().endsWith("/imports/")) {
                    if (request.method() === "GET")
                        return route.fulfill({
                            json: {
                                active: ["idle", "succeeded"].includes(status)
                                    ? null
                                    : job(),
                                latest: status === "succeeded" ? job() : null,
                            },
                        });
                    expect(request.headers()["content-type"]).toContain(
                        "multipart/form-data",
                    );
                    status = "review";
                    return route.fulfill({ status: 201, json: job() });
                }
                if (request.url().endsWith("/answers/")) {
                    answers.push(request.postDataJSON());
                    version = 2;
                    status = "uploaded";
                    await route.fulfill({ json: job() });
                    status = "review";
                    return;
                }
                if (request.url().endsWith("/confirm/")) {
                    confirms.push(request.postDataJSON());
                    status = "writing";
                }
                return route.fulfill({ json: job() });
            });
            await openPlant(page, tr ? "Üretim" : "Production");
            const button = (name: string) =>
                page.getByRole("button", { name, exact: true });
            const choose = button(tr ? "Dosya içe aktar" : "Import a file");
            await expect(choose).toBeVisible();
            const picker = page.waitForEvent("filechooser");
            await choose.click();
            expect((await picker).isMultiple()).toBe(false);
            const input = page.locator("input[type=file]");
            await expect(input).toHaveAttribute("accept", /\.xlsx/);
            await input.setInputFiles({
                name: "meter.xlsx",
                mimeType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                buffer: Buffer.from("synthetic"),
            });
            await page
                .getByLabel(
                    tr
                        ? "Üretim değerleri hangi sütunda?"
                        : "Which column holds production?",
                )
                .selectOption({ label: "Generation" });
            await page.getByRole("radio", { name: /12:00.*12:15/ }).check();
            await page.getByRole("radio", { name: "kW", exact: true }).check();
            await button(tr ? "İncelemeyi güncelle" : "Update review").click();
            await expect(
                page.getByText(
                    tr ? "İnceleme güncelleniyor…" : "Updating the review…",
                ),
            ).toBeVisible();
            expect(answers).toEqual([
                {
                    review_version: 1,
                    column: "Generation",
                    timestamp_edge: "start",
                    unit: "kW",
                },
            ]);
            const confirm = button(
                tr ? "İçe aktarmayı onayla" : "Confirm import",
            );
            await expect(confirm).toBeVisible();
            await expect(
                page.getByText(tr ? "Zaten aynı" : "Already equal", {
                    exact: true,
                }),
            ).toHaveCount(0);
            await expect(
                page.getByText(
                    tr
                        ? "Değişecek sayaç okumaları"
                        : "Meter readings to replace",
                ),
            ).toBeVisible();
            const review = page.getByRole("region", {
                name: tr ? "İçe aktarmayı incele" : "Review import",
            });
            await expect(review).toContainText(width === 390 ? "kWh" : "MWh");
            const reasons = tr
                ? "Santral kapasitesinin üstünde (2), Okunamayan değer (3)"
                : "Above plant capacity (2), Unreadable value (3)";
            await expect(review).toContainText(reasons);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
            if (width === 1280) {
                const cancel = button(tr ? "İptal" : "Cancel");
                expect((await confirm.boundingBox())?.y).toBe(
                    (await cancel.boundingBox())?.y,
                );
            }
            await confirm.click();
            await expect(
                page.getByText(
                    tr ? /Geçmiş içe aktarılıyor/ : /Importing history/,
                ),
            ).toBeVisible();
            expect(confirms).toEqual([{ review_version: 2 }]);
            status = "succeeded";
            await expect(
                page.getByText(
                    tr ? /96 değer içe aktarıldı/ : /Imported 96 values/,
                ),
            ).toBeVisible();
            await expect(
                page.getByText(
                    tr
                        ? /santral kapasitesinin üstünde/i
                        : /above plant capacity/i,
                ),
            ).toBeVisible();
            await expect(page.locator("#production-import")).toContainText(
                (tr ? "5 reddedildi: " : "5 refused: ") + reasons,
            );
            await expect(
                page.getByText(
                    tr
                        ? "Reddedilen satırları indir (CSV)"
                        : "Download refused rows (CSV)",
                ),
            ).toBeVisible();
            await button(tr ? "Kapat" : "Dismiss").click();
            await expect(
                page.getByText(
                    tr ? /96 değer içe aktarıldı/ : /Imported 96 values/,
                ),
            ).toHaveCount(0);
        });
    }
}

test("a partial stop after worker retries keeps the saved count without blaming edits", async ({
    page,
}) => {
    await signIn(page, { language: "en" });
    await serveProduction(page, [{ can_edit: true }]);
    await page.route("**/production/imports/", (route) =>
        route.fulfill({
            json: {
                active: null,
                latest: {
                    id: 42,
                    status: "stopped",
                    stop_reason: "attempts_exhausted",
                    review: {},
                    progress: { written: 96 },
                    has_refused_csv: false,
                },
            },
        }),
    );
    await openPlant(page, "Production");
    await expect(page.locator("#production-import")).toContainText(
        "Import stopped after 96 values. Saved days remain. Upload the same file again to finish.",
    );
});
