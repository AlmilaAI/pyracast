import { test, expect } from "./support/test";
import { openPlant, serveProduction, signIn } from "./support/plant-screens";
import { unlicensed800KwUnits, licensed100MwUnits } from "./support/workspace";
import { XLSX } from "../src/lib/export-file";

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
                has_refused_rows: true,
                progress: {
                    days_done: 1,
                    days_total: 365,
                    written: 96,
                    ...refusals,
                },
                review: {
                    questions:
                        version === 1 ? ["column", "timestamp_edge"] : [],
                    ...(version > 1
                        ? { column: "Generation", timestamp_edge: "start" }
                        : {}),
                    column_options: ["Generation", "Temperature"].map(
                        (column) => ({
                            column,
                            fits_capacity: true,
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
                    period: {
                        first_day: "2026-01-01",
                        last_day: "2026-12-31",
                        days: 365,
                    },
                    writable: 96,
                    unchanged: 0,
                    displaced_typed: 4,
                    displaced_imported: 5,
                    displaced_earlier_entered: 2,
                    displaced_meter: 3,
                    offset_minutes: 45,
                    findings: {
                        above_capacity: {
                            count: 12,
                            days: 5,
                            first_days: [
                                "2026-05-04",
                                "2026-05-07",
                                "2026-05-09",
                            ],
                        },
                        no_production: {
                            count: 1,
                            days: 1,
                            first_days: ["2026-06-01"],
                        },
                    },
                    ...refusals,
                    samples: [
                        {
                            raw: "400",
                            energy_mwh: 0.1,
                            start: "12:00",
                            end: "12:15",
                        },
                    ],
                    warnings: [
                        "sun_offset_warning",
                        "timestamp_edge_sun_mismatch",
                    ],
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
            const choose = button(
                tr ? "Üretim dosyası yükle" : "Upload production file",
            );
            await expect(choose).toBeVisible();
            await expect(
                page.getByText(
                    tr
                        ? "Tarih, saat ve üretim içeren CSV, .txt veya Excel (.xlsx), en fazla 7 MB."
                        : "CSV, .txt or Excel (.xlsx) with date, time and production, up to 7 MB.",
                    { exact: true },
                ),
            ).toBeVisible();
            const picker = page.waitForEvent("filechooser");
            await choose.click();
            expect((await picker).isMultiple()).toBe(false);
            const input = page.locator("input[type=file]");
            await expect(input).toHaveAttribute("accept", ".csv,.txt,.xlsx");
            await input.setInputFiles({
                name: "meter.xlsx",
                mimeType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                buffer: Buffer.from("synthetic"),
            });
            const column = page.getByLabel(
                tr
                    ? "Üretim değerleri hangi sütunda?"
                    : "Which column holds production?",
            );
            await expect(column).toHaveValue("");
            await column.selectOption({ label: "Generation" });
            await expect(
                page.getByText(tr ? /arasını kapsıyor/ : /The file covers/),
            ).toHaveCount(0);
            await expect(
                page.getByRole("radio", { checked: true }),
            ).toHaveCount(0);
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
            const confirm = button(tr ? "Yüklemeyi onayla" : "Confirm upload");
            await expect(confirm).toBeVisible();
            await expect(
                page.getByText(tr ? "Zaten aynı" : "Already equal", {
                    exact: true,
                }),
            ).toHaveCount(0);
            const review = page.getByRole("region", {
                name: tr ? "Dosyayı incele" : "Review file",
            });
            // R9: exact merged saved count (5 imported + 2 earlier entered + 3 meter = 10) and distinct hand-entered count (4).
            const countRow = (label: string) =>
                review
                    .locator(".import-counts > div")
                    .filter({ has: page.locator("dt", { hasText: label }) })
                    .locator("dd");
            await expect(
                countRow(
                    tr
                        ? "Değişecek kayıtlı değerler"
                        : "Saved values to replace",
                ),
            ).toHaveText("10");
            await expect(
                countRow(
                    tr
                        ? "Değişecek elle girilen değerler"
                        : "Hand-entered values to replace",
                ),
            ).toHaveText("4");
            await expect(
                countRow(
                    tr
                        ? "Santralin üretebileceğinin üstünde; yüklenmeyecek4 Mayıs 2026, 7 Mayıs 2026, 9 Mayıs 2026 ve 2 gün daha"
                        : "Above what the plant can deliver; will not be uploaded4 May 2026, 7 May 2026, 9 May 2026 and 2 more days",
                ),
            ).toHaveText("12");
            await expect(
                countRow(
                    tr
                        ? "Santralin üretmediği günler1 Haziran 2026"
                        : "Days the plant did not produce1 June 2026",
                ),
            ).toHaveText("1");
            await expect(
                review.getByText(
                    tr
                        ? "Üretim saatleri yerel gün ışığından +45 dakika kaymış görünüyor. Onaylamadan önce saatleri kontrol edin."
                        : "Production times are shifted by +45 minutes from local daylight. Check the times before confirming.",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(
                review.getByText(
                    tr
                        ? "Gün ışığı saatleri diğer seçeneğe daha iyi uyuyor. Onaylamadan önce seçiminizi kontrol edin."
                        : "Daylight hours fit the other time choice better. Check your selection before confirming.",
                    { exact: true },
                ),
            ).toHaveCount(0);
            await expect(
                review.getByTestId("timestamp-edge-readings"),
            ).toContainText(
                tr ? "Gün ışığına daha yakın" : "Closer to daylight",
            );
            await expect(
                review.getByText("Europe/Istanbul", { exact: true }),
            ).toHaveCount(0);
            await expect(
                page.getByText(
                    tr ? "Dosya incelemeye hazır." : "File ready for review.",
                    { exact: true },
                ),
            ).toHaveCount(0);
            await expect(
                review.getByText(
                    tr
                        ? "Dosya 1 Ocak 2026 – 31 Aralık 2026 arasını kapsıyor (365 gün)."
                        : "The file covers 1 January 2026 to 31 December 2026 (365 days).",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(review).toContainText(width === 390 ? "kWh" : "MWh");
            const reasons = tr
                ? "Santralin kurulu gücünün üstünde (2), Okunamayan değer (3)"
                : "Above the plant's capacity (2), Unreadable value (3)";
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
            const warning = page.getByText(
                tr
                    ? "Dosyanın kapsadığı dönemde bir değeri değiştirmek yüklemeyi durdurur."
                    : "Changing a value in the file's period stops the upload.",
                { exact: true },
            );
            await expect(warning).toHaveCount(0);
            await expect(page.getByRole("table")).toHaveCount(0);
            await expect(
                review.getByRole("heading", {
                    name: tr
                        ? "Örnekler: dosyadaki → kaydedilecek"
                        : "Examples: in the file → to be saved",
                }),
            ).toBeVisible();
            await confirm.click();
            await expect(
                page.getByText(tr ? /Geçmiş yükleniyor/ : /Uploading history/),
            ).toBeVisible();
            await expect(warning).toBeVisible();
            expect(confirms).toEqual([{ review_version: 2 }]);
            status = "succeeded";
            await expect(
                page.getByText(tr ? /96 değer yüklendi/ : /Uploaded 96 values/),
            ).toBeVisible();
            await expect(
                page.getByText(
                    tr
                        ? /santralin kurulu gücünün üstünde/i
                        : /above the plant's capacity/i,
                ),
            ).toBeVisible();
            await expect(warning).toHaveCount(0);
            await expect(page.locator("#production-import")).toContainText(
                (tr ? "5 reddedildi: " : "5 refused: ") + reasons,
            );
            await expect(
                page.getByText(
                    tr
                        ? "Reddedilen satırları indir (Excel)"
                        : "Download refused rows (Excel)",
                ),
            ).toBeVisible();
            await button(tr ? "Kapat" : "Dismiss").click();
            await expect(
                page.getByText(tr ? /96 değer yüklendi/ : /Uploaded 96 values/),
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
                    has_refused_rows: false,
                },
            },
        }),
    );
    await openPlant(page, "Production");
    await expect(page.locator("#production-import")).toContainText(
        "Upload stopped after 96 values. Upload the same file again to finish.",
    );
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    test.describe(`production file decisions in ${language}`, () => {
        test.use({ viewport: { width: 390, height: 844 } });
        test.beforeEach(async ({ page }) => {
            await signIn(page, { language });
            await serveProduction(page, [{ can_edit: true }]);
        });
        test("a column without a numeric example still accepts the time answer", async ({
            page,
        }) => {
            const active = {
                id: 17,
                status: "review",
                review_version: 1,
                file_name: "formulas.xlsx",
                timezone: "Europe/Istanbul",
                measurement_basis: "net_export",
                interval_minutes: 15,
                file_unit: "kW",
                display_units: unlicensed800KwUnits,
                progress: {},
                review: {
                    questions: ["timestamp_edge"],
                    column: "Production kW",
                    column_options: [
                        {
                            column: "Production kW",
                            non_empty: 0,
                            fits_capacity: false,
                            inferred_unit: "kW",
                            unit_choices: [],
                            example_producing_row: {},
                        },
                    ],
                    warnings: [],
                },
            };
            await page.route("**/production/imports/", (route) =>
                route.fulfill({ json: { active, latest: null } }),
            );
            await page.route("**/production/imports/17/answers/", (route) => {
                expect(route.request().postDataJSON()).toEqual({
                    review_version: 1,
                    timestamp_edge: "end",
                });
                return route.fulfill({
                    json: {
                        ...active,
                        review_version: 2,
                        status: "uploaded",
                        review: {},
                    },
                });
            });
            await openPlant(page, tr ? "Üretim" : "Production");
            const update = page.getByRole("button", {
                name: tr ? "İncelemeyi güncelle" : "Update review",
            });
            await expect(update).toBeDisabled();
            await expect(
                page.getByRole("radio", { checked: true }),
            ).toHaveCount(0);
            await expect(page.getByRole("radio")).toHaveCount(2);
            await page
                .getByRole("radio", {
                    name: tr ? "Aralığın sonunu" : "The end of the interval",
                    exact: true,
                })
                .check();
            await update.click();
            await expect(
                page.getByText(
                    tr ? "İnceleme güncelleniyor…" : "Updating the review…",
                ),
            ).toBeVisible();
        });

        test("readings beside production can be added without changing it", async ({
            page,
        }) => {
            const sensor = {
                first_day: "2026-03-01",
                last_day: "2026-11-30",
                coverage_percent: 97,
            };
            const asking = {
                id: 17,
                status: "review",
                review_version: 1,
                file_name: "full.xlsx",
                timezone: "Europe/Istanbul",
                measurement_basis: "net_export",
                interval_minutes: 15,
                file_unit: "kW",
                display_units: unlicensed800KwUnits,
                progress: {},
                review: {
                    questions: ["light_column"],
                    light_options: ["Light A", "Light B"],
                    column: "Production kW",
                    column_options: [
                        {
                            column: "Production kW",
                            fits_capacity: true,
                            inferred_unit: "kW",
                            unit_choices: [],
                            example_producing_row: {},
                        },
                    ],
                    warnings: [],
                },
            };
            const found = {
                ...asking,
                review_version: 2,
                review: {
                    ...asking.review,
                    questions: [],
                    writable: 480,
                    unchanged: 960,
                    sensors: [
                        { quantity: "light", ...sensor },
                        { quantity: "panel_temperature", ...sensor },
                    ],
                },
            };
            let active: object | null = asking;
            let latest: object | null = null;
            const sent: unknown[] = [];
            await page.route("**/production/imports/**", (route) => {
                const request = route.request();
                if (request.method() === "GET")
                    return route.fulfill({ json: { active, latest } });
                sent.push(request.postDataJSON());
                active = request.url().endsWith("/answers/")
                    ? found
                    : {
                          ...found,
                          status: "writing",
                          progress: { days_done: 0, days_total: 0, written: 0 },
                      };
                return route.fulfill({ json: active });
            });
            await openPlant(page, tr ? "Üretim" : "Production");
            const panel = page.locator("#production-import");
            const update = page.getByRole("button", {
                name: tr ? "İncelemeyi güncelle" : "Update review",
            });
            await expect(update).toBeDisabled();
            await page
                .getByLabel(
                    tr
                        ? "Işık ölçümü hangi sütunda?"
                        : "Which column holds the light readings?",
                )
                .selectOption({ label: "Light B" });
            await update.click();
            await expect(panel).toContainText(
                tr
                    ? "Işık ve panel sıcaklığı ölçümü de bulundu: 1 Mart 2026 – 30 Kasım 2026, dolu değerler: %97."
                    : "Light and panel temperature readings were found too: 1 March 2026 to 30 November 2026, 97% of values present.",
            );
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(390);
            await page
                .getByRole("button", {
                    name: tr
                        ? "Yalnız bu ölçümleri ekle, üretim aynı kalsın"
                        : "Add only these readings, keep production",
                })
                .click();
            await expect(panel.locator("#import-status")).toHaveText(
                tr
                    ? "Yükleme onaylandı. Başlamak için bekleniyor…"
                    : "Upload confirmed. Waiting to start…",
            );
            expect(sent).toEqual([
                { review_version: 1, light_column: "Light B" },
                { review_version: 2, sensors_only: true },
            ]);
            latest = {
                ...found,
                status: "succeeded",
                progress: { written: 0, sensor_readings: 1440 },
            };
            active = null;
            await expect(panel.locator("#import-status")).toHaveText(
                tr
                    ? "1.440 sensör ölçümü kaydedildi"
                    : "1,440 sensor readings saved",
            );
        });

        test("light readings found without panel temperature are named alone", async ({
            page,
        }) => {
            const active = {
                id: 17,
                status: "review",
                review_version: 1,
                file_name: "old.xlsx",
                timezone: "Europe/Istanbul",
                measurement_basis: "net_export",
                interval_minutes: 15,
                file_unit: "kW",
                display_units: unlicensed800KwUnits,
                progress: {},
                review: {
                    questions: [],
                    column_options: [],
                    warnings: [],
                    gap_intervals: 12,
                    sensors: [
                        {
                            quantity: "light",
                            first_day: "2026-03-01",
                            last_day: "2026-11-30",
                            coverage_percent: 97,
                        },
                    ],
                },
            };
            await page.route("**/production/imports/", (route) =>
                route.fulfill({ json: { active, latest: null } }),
            );
            await openPlant(page, tr ? "Üretim" : "Production");
            const review = page.getByRole("region", {
                name: tr ? "Dosyayı incele" : "Review file",
            });
            await expect(review).toContainText(
                tr
                    ? "Işık ölçümü de bulundu: 1 Mart 2026 – 30 Kasım 2026, dolu değerler: %97."
                    : "Light readings were found too: 1 March 2026 to 30 November 2026, 97% of values present.",
            );
        });

        for (const days of [0, 7]) {
            test(`a queued import reports ${days} days of progress`, async ({
                page,
            }) => {
                await page.route("**/production/imports/", (route) =>
                    route.fulfill({
                        json: {
                            active: {
                                id: 17,
                                status: "queued",
                                progress: {
                                    days_done: days,
                                    days_total: 21,
                                    written: days * 96,
                                },
                                review: {},
                            },
                            latest: null,
                        },
                    }),
                );
                await openPlant(page, tr ? "Üretim" : "Production");
                const progress = page.getByRole("progressbar");
                await expect(progress).toHaveAttribute("value", String(days));
                await expect(progress).toHaveAccessibleName(
                    days
                        ? tr
                            ? "Geçmiş yükleniyor (7 / 21 gün)…"
                            : "Uploading history (7 of 21 days)…"
                        : tr
                          ? "Yükleme onaylandı. Başlamak için bekleniyor…"
                          : "Upload confirmed. Waiting to start…",
                );
            });
        }

        for (const fits of [true, false]) {
            test(`the time needs an answer with ${fits ? "one fitting column" : "no fitting columns"}`, async ({
                page,
            }) => {
                const option = (column: string, fits_capacity: boolean) => ({
                    column,
                    fits_capacity,
                    inferred_unit: "kW",
                    unit_choices: [],
                    example_producing_row: {
                        raw: "12:00",
                        start: "12:00–12:15",
                        end: "11:45–12:00",
                    },
                });
                const active = {
                    id: 17,
                    status: "review",
                    review_version: 1,
                    file_name: "meter.xlsx",
                    timezone: "Europe/Istanbul",
                    measurement_basis: "net_export",
                    interval_minutes: 15,
                    display_units: unlicensed800KwUnits,
                    progress: {},
                    review: {
                        questions: ["column", "timestamp_edge"],
                        column_options: [
                            option("Low kW", false),
                            option("Generation kW", fits),
                        ],
                        warnings: [],
                        period: {
                            first_day: "2026-01-01",
                            last_day: "2026-12-31",
                            days: 365,
                        },
                    },
                };
                await page.route("**/production/imports/", (route) =>
                    route.fulfill({ json: { active, latest: null } }),
                );
                await openPlant(page, tr ? "Üretim" : "Production");
                const column = page.getByRole("combobox", {
                    name: tr
                        ? "Üretim değerleri hangi sütunda?"
                        : "Which column holds production?",
                });
                await expect(column).toHaveValue(fits ? "Generation kW" : "");
                if (!fits) await column.selectOption("Generation kW");
                const question = page.getByRole("group", {
                    name: tr
                        ? "Her satırdaki saat neyi gösteriyor?"
                        : "What does the time in each row mark?",
                    exact: true,
                });
                await expect(question).toBeVisible();
                await expect(
                    question.getByText(
                        tr ? "Aralığın başını" : "The start of the interval",
                        { exact: true },
                    ),
                ).toBeVisible();
                await expect(
                    question.getByText(
                        tr ? "Aralığın sonunu" : "The end of the interval",
                        { exact: true },
                    ),
                ).toBeVisible();
                await expect(
                    question.getByRole("radio", { checked: true }),
                ).toHaveCount(0);
                const update = page.getByRole("button", {
                    name: tr ? "İncelemeyi güncelle" : "Update review",
                });
                await expect(update).toBeDisabled();
                await question
                    .getByRole("radio", { name: /11:45.*12:00/ })
                    .check();
                await expect(update).toBeEnabled();
                await column.selectOption("Low kW");
                await expect(column).toHaveValue("Low kW");
                await expect(
                    question.getByRole("radio", { checked: true }),
                ).toHaveCount(0);
            });
        }

        test("keeping or stopping a running import requires an explicit choice", async ({
            page,
        }) => {
            let cancelled = 0;
            const job = {
                id: 17,
                status: "writing",
                progress: { days_done: 7, days_total: 21, written: 672 },
                review: {},
            };
            const stopped = { ...job, status: "cancelled" };
            await page.route("**/production/imports/", (route) =>
                route.fulfill({
                    json: cancelled
                        ? { active: null, latest: stopped }
                        : { active: job, latest: null },
                }),
            );
            await page.route("**/production/imports/17/cancel/", (route) => {
                expect(route.request().method()).toBe("POST");
                cancelled++;
                return route.fulfill({ json: stopped });
            });
            await openPlant(page, tr ? "Üretim" : "Production");
            const progress = page.getByRole("progressbar");
            await expect(progress).toHaveAttribute("value", "7");
            await expect(progress).toHaveAttribute("max", "21");
            await expect(
                page.getByText(
                    tr
                        ? "Sayfadan ayrılabilirsiniz; yükleme sürer."
                        : "You can leave this page; the upload continues.",
                    { exact: true },
                ),
            ).toBeVisible();
            const cancel = page.getByRole("button", {
                name: tr ? "İptal" : "Cancel",
                exact: true,
            });
            await cancel.click();
            const dialog = page.getByRole("dialog", {
                name: tr ? "Yükleme durdurulsun mu?" : "Stop the upload?",
                exact: true,
            });
            await expect(
                dialog.getByText(
                    tr
                        ? "Kaydedilen günler kalır."
                        : "Days already saved stay.",
                    { exact: true },
                ),
            ).toBeVisible();
            const keep = dialog.getByRole("button", {
                name: tr ? "Sürdür" : "Keep uploading",
                exact: true,
            });
            await expect(keep).toBeFocused();
            await keep.click();
            await expect(dialog).toBeHidden();
            await expect(cancel).toBeFocused();
            await expect(progress).toBeVisible();
            expect(cancelled).toBe(0);
            await cancel.click();
            await dialog
                .getByRole("button", {
                    name: tr ? "Durdur" : "Stop",
                    exact: true,
                })
                .click();
            await expect(page.locator("#production-import")).toContainText(
                tr
                    ? "672 değerden sonra iptal edildi"
                    : "cancelled after 672 values",
            );
            await expect(progress).toHaveCount(0);
            expect(cancelled).toBe(1);
        });
    });
}

test("uploading from the footer on a populated 390 px day scrolls the review heading into view, focuses it once, and keeps scroll position across polls", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await signIn(page, { language: "en" });
    const populatedRows = Array.from({ length: 18 }, (_, index) => {
        const start = Date.parse("2026-11-09T03:00:00Z") + index * 3_600_000;
        return {
            starts_at: new Date(start).toISOString(),
            ends_at: new Date(start + 3_600_000).toISOString(),
            revision_id: index + 1,
            energy_mwh: 1.5,
            can_edit: true,
        };
    });
    await serveProduction(page, populatedRows);

    let activeJob: Record<string, unknown> | null = null;
    let polls = 0;
    const reviewJob = {
        id: 23,
        status: "review",
        review_version: 1,
        file_name: "meter.csv",
        timezone: "Europe/Istanbul",
        measurement_basis: "net_export",
        interval_minutes: 60,
        file_unit: "MWh",
        display_units: licensed100MwUnits,
        has_refused_rows: false,
        progress: {},
        review: {
            questions: [],
            column: "MWh",
            column_options: [
                {
                    column: "MWh",
                    fits_capacity: true,
                    inferred_unit: "MWh",
                    unit_choices: ["MWh"],
                    example_producing_row: {},
                },
            ],
            period: {
                first_day: "2026-11-01",
                last_day: "2026-11-09",
                days: 9,
            },
            writable: 24,
            unchanged: 0,
            warnings: [],
        },
    };
    await page.route("**/production/imports/**", async (route) => {
        const request = route.request();
        if (request.url().endsWith("/imports/") && request.method() === "GET") {
            polls++;
            return route.fulfill({ json: { active: activeJob, latest: null } });
        }
        if (
            request.url().endsWith("/imports/") &&
            request.method() === "POST"
        ) {
            activeJob = reviewJob;
            return route.fulfill({ status: 201, json: reviewJob });
        }
        return route.fulfill({ json: reviewJob });
    });

    await openPlant(page, "Production");
    const upload = page.getByRole("button", {
        name: "Upload production file",
        exact: true,
    });
    await expect(upload).toBeVisible();
    await upload.scrollIntoViewIfNeeded();
    const scrolledDown = await page.evaluate(() => window.scrollY);
    expect(scrolledDown).toBeGreaterThan(200);

    await page.locator("#production-import input").setInputFiles({
        name: "meter.csv",
        mimeType: "text/csv",
        buffer: Buffer.from(
            "Start,End,MWh\n2026-11-09 08:00,2026-11-09 09:00,1\n",
        ),
    });
    const heading = page.getByRole("heading", {
        name: "Review file",
        exact: true,
    });
    await expect(heading).toBeVisible();
    await expect(heading).toBeInViewport();
    await expect(heading).toBeFocused();

    // User scrolls back down; a subsequent background poll must not steal scroll or focus.
    await page.evaluate(() => window.scrollTo(0, 600));
    const afterUserScroll = await page.evaluate(() => window.scrollY);
    expect(afterUserScroll).toBeGreaterThan(200);
    const pollsBefore = polls;
    await page.clock.runFor(30_000);
    expect(polls).toBeGreaterThanOrEqual(pollsBefore);
    expect(await page.evaluate(() => window.scrollY)).toBe(afterUserScroll);
});

test("upload validation, conflict reporting and terminal import statuses render without reloading", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await signIn(page, { language: "en" });
    await serveProduction(page, []);

    const baseJob = {
        id: 30,
        review_version: 1,
        file_name: "meter.csv",
        timezone: "Europe/Istanbul",
        measurement_basis: "net_export",
        interval_minutes: 60,
        file_unit: "MWh",
        display_units: licensed100MwUnits,
        has_refused_rows: false,
        finished_at: "2026-11-10T09:00:00Z",
        progress: { written: 0, unchanged: 0, refused: 0, gap_intervals: 0 },
        review: { column_options: [], questions: [], warnings: [] },
    };

    const outcomes: Array<
        | { status: 409; code: string; message: string }
        | { status: 201; job: Record<string, unknown> }
    > = [
        {
            status: 409,
            code: "production_import_in_progress",
            message: "Busy",
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 31,
                status: "refused",
                review: {
                    ...baseJob.review,
                    refusal_code: "sun_offset_exceeded",
                    offset_minutes: -90,
                },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 32,
                status: "refused",
                review: {
                    ...baseJob.review,
                    refusal_code: "wrong_meter_basis",
                    file_basis: "ac_generation",
                },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 33,
                status: "refused",
                review: {
                    ...baseJob.review,
                    refusal_code: "wrong_meter_basis",
                },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 34,
                status: "refused",
                review: { ...baseJob.review, refusal_code: "no_valid_rows" },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 35,
                status: "refused",
                review: {
                    ...baseJob.review,
                    refusal_code: "incompatible_columns",
                },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 36,
                status: "succeeded",
                progress: { written: 0, unchanged: 24, refused: 0 },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 37,
                status: "stopped",
                stop_reason: "revisions_changed",
                progress: { written: 0 },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 38,
                status: "stopped",
                stop_reason: "revisions_changed",
                progress: { written: 12 },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 39,
                status: "stopped",
                stop_reason: "attempts_exhausted",
                progress: { written: 0 },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 40,
                status: "expired",
                progress: { written: 5 },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 41,
                status: "cancelled",
                progress: { written: 0 },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 41,
                status: "refused",
                review: {
                    refusal_code: "unsupported_interval",
                    mixed_days: {
                        count: 4,
                        days: 4,
                        first_days: ["2026-05-01", "2026-05-02", "2026-05-03"],
                    },
                },
            },
        },
        {
            status: 201,
            job: {
                ...baseJob,
                id: 43,
                status: "refused",
                review: { refusal_code: "no_times" },
            },
        },
    ];
    let step = 0;
    let latestJob: Record<string, unknown> | null = null;
    await page.route("**/production/imports/**", async (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: { active: null, latest: latestJob } });
        }
        const outcome = outcomes[step++]!;
        if (outcome.status === 409) {
            return route.fulfill({
                status: 409,
                json: { code: outcome.code, message: outcome.message },
            });
        }
        latestJob = outcome.job;
        return route.fulfill({ status: 201, json: outcome.job });
    });

    await openPlant(page, "Production");
    const panel = page.locator("#production-import");
    const fileInput = panel.locator("input[type=file]");

    await fileInput.setInputFiles({
        name: "legacy.xls",
        mimeType: "application/vnd.ms-excel",
        buffer: Buffer.from("x"),
    });
    await expect(panel.locator(".notice.error")).toContainText(".xlsx");

    await fileInput.setInputFiles({
        name: "notes.pdf",
        mimeType: "application/pdf",
        buffer: Buffer.from("x"),
    });
    await expect(panel.locator(".notice.error")).toContainText("CSV");

    const uploadText = () =>
        fileInput.setInputFiles({
            name: "meter.txt",
            mimeType: "text/plain",
            buffer: Buffer.from("Start\tEnd\tMWh\n"),
        });

    await uploadText();
    await expect(panel.locator(".notice.error")).toContainText("already");

    const expectedTexts = [
        "Production times are 90 minutes away from local daylight",
        "This file is for Inverter output, but the plant is set to Energy delivered to the grid.",
        "This file could not be uploaded.",
        "No valid values could be uploaded from this file.",
        "Check the dates and column headings, then upload the file again.",
        "Every value in this file was already saved. Nothing changed.",
        "Production values changed. Upload the file again.",
        "Upload stopped after 12 values.",
        "The upload could not be updated. Try again.",
        "Upload expired after 5 values.",
        "Upload cancelled.",
        "These days do not keep one interval of 15, 30 or 60 minutes: 1 May 2026, 2 May 2026, 3 May 2026 and 1 more day. Put the whole day on one interval",
        "No date and time could be read in this file.",
    ];
    const statusLine = panel.locator("#import-status");
    for (const expected of expectedTexts) {
        await uploadText();
        await expect(statusLine).toContainText(expected);
    }
});

for (const language of ["en", "tr"] as const) {
    test(`a phone says why a file is refused and takes a wrapped heading in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language });
        await serveProduction(page, [{ can_edit: true }]);
        const option = (column: string, refusal_code?: string) => ({
            column,
            fits_capacity: true,
            inferred_unit: refusal_code ? "" : "kWh",
            unit_choices: [],
            example_producing_row: refusal_code
                ? {}
                : { raw: "12:00", start: "12:00–13:00", end: "11:00–12:00" },
            refusal_code,
        });
        const job = {
            id: 50,
            status: "review",
            review_version: 1,
            file_name: "meter.xlsx",
            timezone: "Europe/Istanbul",
            measurement_basis: "net_export",
            interval_minutes: 60,
            display_units: unlicensed800KwUnits,
            progress: {},
            review: {
                questions: ["column", "timestamp_edge"],
                column_options: [
                    option("Generation\n(kWh)"),
                    option("Total (kWh)", "formula_column"),
                ],
                warnings: [],
            },
        };
        let latest: Record<string, unknown> | null = null;
        const answers: unknown[] = [];
        await page.route("**/production/imports/**", (route) => {
            const url = route.request().url();
            if (url.endsWith("/answers/"))
                answers.push(route.request().postDataJSON());
            return route.fulfill({
                json: url.endsWith("/imports/")
                    ? { active: latest ? null : job, latest }
                    : job,
            });
        });
        const open = () => openPlant(page, tr ? "Üretim" : "Production");
        const fits = async () =>
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(390);
        await open();
        const column = page.getByRole("combobox", {
            name: tr
                ? "Üretim değerleri hangi sütunda?"
                : "Which column holds production?",
        });
        const formulas = page.getByText(
            tr
                ? "Saat veya üretim sütunu formül içeriyor. Excel'de sütunu kopyalayıp aynı yere değer olarak yapıştırın ve dosyayı yeniden yükleyin."
                : "The time or production column holds formulas. In Excel, copy the column, paste it back as values, and upload the file again.",
            { exact: true },
        );
        await expect(column).toHaveValue("");
        await column.selectOption({ index: 2 });
        await expect(formulas).toBeVisible();
        await expect(page.getByRole("radio")).toHaveCount(0);
        await column.selectOption({ index: 1 });
        await expect(formulas).toHaveCount(0);
        await page.getByRole("radio", { name: /12:00.*13:00/ }).check();
        await fits();
        await page
            .getByRole("button", {
                name: tr ? "İncelemeyi güncelle" : "Update review",
            })
            .click();
        await expect
            .poll(() => answers)
            .toEqual([
                {
                    review_version: 1,
                    column: "Generation\n(kWh)",
                    timestamp_edge: "start",
                },
            ]);

        for (const [review, text] of [
            [
                {
                    refusal_code: "sun_offset_exceeded",
                    offset_minutes: -60,
                    offset_periods: [
                        { first_day: "2025-01-01", last_day: "2025-03-31" },
                        { first_day: "2025-11-01", last_day: "2025-12-31" },
                    ],
                },
                tr
                    ? "Üretim saatleri (1 Ocak 2025 – 31 Mart 2025, 1 Kasım 2025 – 31 Aralık 2025) yerel gün ışığından 60 dakika sapıyor."
                    : "Production times (1 January 2025 – 31 March 2025, 1 November 2025 – 31 December 2025) are 60 minutes away from local daylight.",
            ],
            [
                { refusal_code: "file_limits" },
                tr
                    ? "Bu dosya okunamayacak kadar büyük."
                    : "This file is too large to read.",
            ],
            [
                { refusal_code: "unreadable_file" },
                tr
                    ? "Dosya açılamadı. Parolası varsa kaldırın, Excel'de .xlsx olarak yeniden kaydedip tekrar yükleyin."
                    : "The file could not be opened. Remove its password if it has one, save it again as .xlsx in Excel, and upload it.",
            ],
            [
                { refusal_code: "empty_file" },
                tr
                    ? "Bu dosyada üretim satırı yok. Üretim değerlerini içeren dosyayı yükleyin."
                    : "This file has no production rows. Upload the file that holds the production values.",
            ],
            [
                { refusal_code: "sheets_differ" },
                tr
                    ? "Sayfaların sütun başlıkları farklı. Yalnız üretim sayfalarını bırakıp dosyayı yeniden yükleyin."
                    : "The sheets have different column headings. Keep only the production sheets and upload the file again.",
            ],
            [
                { refusal_code: "repeated_heading" },
                tr
                    ? "İki sütunun başlığı aynı. Her sütuna ayrı bir başlık yazıp dosyayı yeniden yükleyin."
                    : "Two columns have the same heading. Give each column its own heading and upload the file again.",
            ],
            [
                { refusal_code: "column_without_heading" },
                tr
                    ? "Bazı değerlerin sütun başlığı yok. Başlık satırının üstündeki satırları silin, her sütuna başlık yazın ve dosyayı yeniden yükleyin."
                    : "Some values have no column heading. Delete the rows above the headings, give every column a heading, and upload the file again.",
            ],
            [
                { refusal_code: "no_production_column" },
                tr
                    ? "Bu dosyada üretim sütunu bulunamadı. Tarih ve üretim ayrı sütunlarda olmalı."
                    : "No production column was found in this file. Date and production must be in separate columns.",
            ],
        ] as const) {
            latest = { ...job, status: "refused", review };
            await page.reload();
            await expect(page.locator("#import-status")).toContainText(text);
            await fits();
        }
    });
}

test("refused rows download recovers from errors and works when browser storage is blocked", async ({
    page,
}) => {
    await page.addInitScript(() => {
        Object.defineProperty(Storage.prototype, "getItem", {
            configurable: true,
            value: () => {
                throw new Error("storage blocked");
            },
        });
    });
    await signIn(page, { language: "en" });
    await serveProduction(page, [{ can_edit: true }]);

    let downloadAttempts = 0;
    await page.route("**/production/imports/**", (route) => {
        if (route.request().url().endsWith("/refused.xlsx")) {
            downloadAttempts += 1;
            if (downloadAttempts === 1)
                return route.fulfill({
                    status: 500,
                    json: { code: "server_error", message: "Download failed." },
                });
            return route.fulfill({
                status: 200,
                contentType: XLSX,
                body: "workbook",
            });
        }
        return route.fulfill({
            json: {
                active: null,
                latest: {
                    id: 77,
                    status: "succeeded",
                    file_name: "history.csv",
                    display_units: licensed100MwUnits,
                    has_refused_rows: true,
                    review: {},
                    progress: {
                        written: 120,
                        unchanged: 0,
                        refused: 1,
                        refused_by_reason: { unreadable_value: 1 },
                    },
                },
            },
        });
    });

    await openPlant(page, "Production");
    const panel = page.locator("#production-import");
    const downloadButton = panel.getByRole("button", {
        name: "Download refused rows (Excel)",
        exact: true,
    });
    await expect(downloadButton).toBeVisible();

    await downloadButton.click();
    await expect(panel.locator(".notice.error")).toContainText(
        "Download failed.",
    );

    const download = page.waitForEvent("download");
    await downloadButton.click();
    expect((await download).suggestedFilename()).toMatch(
        /^pyracast-.+-refused-rows\.xlsx$/,
    );
});

for (const lang of ["tr", "en"] as const) {
    test(`chartless mismatch shows side-by-side readings, one-tap recalculates with remaining offset, blocks double-tap/stale confirm, and keeps counts unbroken (${lang})`, async ({
        page,
    }) => {
        const tr = lang === "tr";
        await signIn(page, { language: lang });
        await serveProduction(page, [{ can_edit: true }]);

        let version = 2;
        let status: "review" | "analysing" | "queued" | "refused" = "review";
        let edge: "start" | "end" = "start";
        let offsetMinutes: number | undefined = 45;
        let offsetPeriods:
            { first_day: string; last_day: string }[] | undefined = undefined;
        let warnings: string[] = [
            "sun_offset_warning",
            "timestamp_edge_sun_mismatch",
        ];
        let refusalCode: string | undefined = undefined;
        const postedAnswers: Record<string, unknown>[] = [];
        const postedConfirms: Record<string, unknown>[] = [];
        let staleNext = false;
        let answerGate: Promise<void> | null = null;
        let releaseAnswers: () => void = () => {};

        const buildJob = () => ({
            id: 41,
            status,
            file_name: "meter.xlsx",
            file_unit: "kW",
            interval_minutes: 15,
            measurement_basis: "net_export",
            timezone: "Europe/Istanbul",
            display_units: unlicensed800KwUnits,
            review_version: version,
            has_refused_rows: false,
            progress: { days_done: 0, days_total: 365, written: 0 },
            review: {
                questions: [],
                column: "Generation",
                timestamp_edge: edge,
                column_options: [
                    {
                        column: "Generation",
                        fits_capacity: true,
                        unit_choices: ["kW", "kWh"],
                        inferred_unit: "kW",
                        example_producing_row: {
                            raw: "12:00",
                            start: "12:00–12:15",
                            end: "11:45–12:00",
                            value: "400",
                        },
                    },
                ],
                period: {
                    first_day: "2026-01-01",
                    last_day: "2026-12-31",
                    days: 365,
                },
                writable: edge === "start" ? 1234 : 1240,
                unchanged: 0,
                displaced_typed: 0,
                displaced_imported: 0,
                displaced_earlier_entered: 0,
                displaced_meter: 0,
                ...(offsetMinutes !== undefined
                    ? { offset_minutes: offsetMinutes }
                    : {}),
                ...(offsetPeriods ? { offset_periods: offsetPeriods } : {}),
                ...(refusalCode ? { refusal_code: refusalCode } : {}),
                findings: {
                    above_capacity: {
                        count: 12,
                        days: 5,
                        first_days: ["2026-05-04", "2026-05-07", "2026-05-09"],
                    },
                },
                samples: [
                    {
                        raw: "400",
                        energy_mwh: 0.1,
                        start: edge === "start" ? "12:00" : "11:45",
                        end: edge === "start" ? "12:15" : "12:00",
                    },
                ],
                warnings,
            },
        });

        await page.route("**/production/imports/**", async (route) => {
            const url = route.request().url();
            if (url.endsWith("/answers/")) {
                const body = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                postedAnswers.push(body);
                if (staleNext) {
                    staleNext = false;
                    return route.fulfill({
                        status: 409,
                        json: {
                            code: "production_import_stale_review",
                            message: "Stale review",
                        },
                    });
                }
                if (answerGate) {
                    const pending = answerGate;
                    answerGate = null;
                    await pending;
                }
                edge = body.timestamp_edge as "start" | "end";
                version += 1;
                status = "analysing";
                return route.fulfill({ json: buildJob() });
            }
            if (url.endsWith("/confirm/")) {
                const body = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                postedConfirms.push(body);
                status = "queued";
                return route.fulfill({ json: buildJob() });
            }
            if (status === "analysing") {
                status = "review";
                offsetMinutes = 30;
                warnings = [];
            }
            return route.fulfill({
                json: {
                    active: status === "refused" ? null : buildJob(),
                    latest: status === "refused" ? buildJob() : null,
                },
            });
        });

        for (const width of [320, 390]) {
            await page.setViewportSize({ width, height: 844 });
            await openPlant(page, tr ? "Üretim" : "Production");
            const counts = page.locator(".import-counts dd");
            await expect(counts.first()).toBeVisible();
            const lineCounts = await counts.evaluateAll((nodes) =>
                nodes.map((node) => {
                    const range = document.createRange();
                    range.selectNodeContents(node);
                    return {
                        text: node.textContent?.trim(),
                        rects: range.getClientRects().length,
                    };
                }),
            );
            expect(lineCounts.length).toBeGreaterThanOrEqual(2);
            for (const entry of lineCounts) {
                expect(entry.rects).toBe(1);
            }
            const overflow = await page.evaluate(
                () => document.documentElement.scrollWidth - window.innerWidth,
            );
            expect(overflow).toBeLessThanOrEqual(0);
        }

        // Chartless review still shows two readings with raw stamp, value + unit, selected & better alternative.
        await expect(page.getByTestId("sunrise-test")).toHaveCount(0);
        const readings = page.getByTestId("timestamp-edge-readings");
        await expect(readings).toBeVisible();
        await expect(readings).toContainText("12:00");
        await expect(readings).toContainText("400 kW");
        await expect(readings).toContainText("12:00–12:15");
        await expect(readings).toContainText("11:45–12:00");
        const startBtn = readings.getByRole("button", { name: /12:00–12:15/ });
        const endBtn = readings.getByRole("button", { name: /11:45–12:00/ });
        await expect(startBtn).toHaveAttribute("aria-pressed", "true");
        await expect(startBtn).toContainText(tr ? "Seçili" : "Selected");
        await expect(endBtn).toContainText(
            tr ? "Gün ışığına daha yakın" : "Closer to daylight",
        );

        // Single offset/warning block above the choices (no duplicate mismatch banner or repeated offset line).
        await expect(page.getByTestId("import-daylight-offset")).toHaveCount(1);
        await expect(page.getByTestId("import-daylight-offset")).toContainText(
            "+45",
        );
        await expect(
            page.locator("#production-import .import-review > .notice"),
        ).toHaveCount(1);
        await expect(
            page.getByText(
                tr
                    ? "Gün ışığı saatleri diğer seçeneğe daha iyi uyuyor. Onaylamadan önce seçiminizi kontrol edin."
                    : "Daylight hours fit the other time choice better. Check your selection before confirming.",
                { exact: true },
            ),
        ).toHaveCount(0);
        await expect(
            page.locator("#production-import .import-sample").first(),
        ).toContainText("12:00–12:15");

        // At 390 px in both TR and EN, the two interval choices sit side by side on one row with non-overlapping bounds.
        const startBox390 = await startBtn.boundingBox();
        const endBox390 = await endBtn.boundingBox();
        expect(startBox390).not.toBeNull();
        expect(endBox390).not.toBeNull();
        expect(Math.abs(startBox390!.y - endBox390!.y)).toBeLessThanOrEqual(1);
        expect(startBox390!.x + startBox390!.width).toBeLessThanOrEqual(
            endBox390!.x,
        );
        expect(endBox390!.x + endBox390!.width).toBeLessThanOrEqual(390);

        // At 200% enlarged text, choices still reflow cleanly without overlap or horizontal overflow.
        await page.evaluate(() => {
            document.documentElement.style.fontSize = "200%";
        });
        const startBoxZoom = await startBtn.boundingBox();
        const endBoxZoom = await endBtn.boundingBox();
        expect(startBoxZoom).not.toBeNull();
        expect(endBoxZoom).not.toBeNull();
        const zoomNoOverlap =
            startBoxZoom!.x + startBoxZoom!.width <= endBoxZoom!.x ||
            startBoxZoom!.y + startBoxZoom!.height <= endBoxZoom!.y;
        expect(zoomNoOverlap).toBe(true);
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth - window.innerWidth,
            ),
        ).toBeLessThanOrEqual(0);
        await page.evaluate(() => {
            document.documentElement.style.fontSize = "";
        });

        // One tap on the other range posts only timestamp_edge + review_version; double-tap sends only once.
        answerGate = new Promise<void>((resolve) => {
            releaseAnswers = resolve;
        });
        await endBtn.click();
        await expect.poll(() => postedAnswers.length).toBe(1);
        await expect(endBtn).toBeDisabled();
        await endBtn.click({ force: true });
        expect(postedAnswers).toEqual([
            { review_version: 2, timestamp_edge: "end" },
        ]);
        releaseAnswers();

        // After server reply: refreshed selection, matching sample interval, unbroken counts, and remaining +30 min offset; no auto-confirm.
        await expect(
            page.getByTestId("timestamp-edge-readings").getByRole("button", {
                name: /11:45–12:00/,
            }),
        ).toHaveAttribute("aria-pressed", "true", { timeout: 10_000 });
        const refreshedSample = page
            .locator("#production-import .import-sample")
            .first();
        await expect(refreshedSample).toContainText("11:45–12:00");
        await expect(refreshedSample).not.toContainText("12:00–12:15");
        await expect(page.getByTestId("import-daylight-offset")).toContainText(
            "+30",
        );
        const postSwitchRects = await page
            .locator(".import-counts dd")
            .evaluateAll((nodes) =>
                nodes.map((node) => {
                    const range = document.createRange();
                    range.selectNodeContents(node);
                    return range.getClientRects().length;
                }),
            );
        for (const rects of postSwitchRects) expect(rects).toBe(1);
        expect(postedConfirms).toEqual([]);

        // 409 stale review disables confirm on the old version until a fresh version arrives.
        staleNext = true;
        await page
            .getByTestId("timestamp-edge-readings")
            .getByRole("button", { name: /12:00–12:15/ })
            .click();
        await expect(
            page.locator("#production-import .notice.error"),
        ).toBeVisible();
        const confirmBtn = page.getByRole("button", {
            name: tr ? "Yüklemeyi onayla" : "Confirm upload",
            exact: true,
        });
        await expect(confirmBtn).toBeDisabled();

        // Fresh version arrives with 0 offset and period qualifier -> confirm re-enables and confirms fresh version.
        version = 4;
        offsetMinutes = 0;
        offsetPeriods = [{ first_day: "2026-05-01", last_day: "2026-05-31" }];
        await page.reload();
        await expect(page.getByTestId("import-daylight-offset")).toContainText(
            "0",
        );
        await expect(page.getByTestId("import-daylight-offset")).toContainText(
            tr ? "Mayıs 2026" : "May 2026",
        );
        await expect(confirmBtn).toBeEnabled();
        await confirmBtn.click();
        await expect
            .poll(() => postedConfirms)
            .toEqual([{ review_version: 4 }]);

        // Terminal sun_offset_exceeded refusal shows refusal message and never enables confirmation.
        status = "refused";
        offsetMinutes = 60;
        offsetPeriods = undefined;
        refusalCode = "sun_offset_exceeded";
        await page.reload();
        await expect(page.locator("#import-status")).toContainText("60");
        await expect(confirmBtn).toHaveCount(0);
    });
}

test("late GET cannot revert fresh review version, network failure locks confirm until verified, and 409 scopes lock to job id", async ({
    page,
}) => {
    await signIn(page, { language: "en" });
    await serveProduction(page, []);

    const makeReview = (
        id: number,
        review_version: number,
        edge: "start" | "end",
        offset: number,
        status = "review",
    ) => ({
        id,
        status,
        file_name: `meter-${id}.xlsx`,
        file_unit: "kW",
        interval_minutes: 15,
        measurement_basis: "net_export",
        timezone: "Europe/Istanbul",
        display_units: unlicensed800KwUnits,
        review_version,
        has_refused_rows: false,
        finished_at: null,
        stop_reason: "",
        progress: {},
        review: {
            questions: [],
            column: "Generation",
            timestamp_edge: edge,
            column_options: [
                {
                    column: "Generation",
                    fits_capacity: true,
                    unit_choices: ["kW"],
                    inferred_unit: "kW",
                    example_producing_row: {
                        raw: "12:00",
                        start: "12:00–12:15",
                        end: "11:45–12:00",
                        value: "400",
                    },
                },
            ],
            period: {
                first_day: "2026-01-01",
                last_day: "2026-12-31",
                days: 365,
            },
            writable: 96,
            unchanged: 0,
            displaced_typed: 0,
            displaced_imported: 0,
            displaced_earlier_entered: 0,
            displaced_meter: 0,
            refused: 0,
            offset_minutes: offset,
            findings: {},
            samples: [],
            warnings: edge === "start" ? ["timestamp_edge_sun_mismatch"] : [],
        },
    });

    let active = makeReview(10, 2, "start", 45);
    let holdNextGet = false;
    let releaseHeldGet: () => void = () => {};
    let heldGetStarted = false;
    let failNextAnswers: "network" | "stale" | null = null;
    let nextGetJob: ReturnType<typeof makeReview> | null = null;
    const confirmed: Array<{ url: string; body: Record<string, unknown> }> = [];

    await page.route("**/production/imports/**", async (route) => {
        const url = route.request().url();
        if (url.endsWith("/answers/")) {
            if (failNextAnswers === "network") {
                failNextAnswers = null;
                return route.abort("failed");
            }
            if (failNextAnswers === "stale") {
                failNextAnswers = null;
                if (nextGetJob) {
                    active = nextGetJob;
                    nextGetJob = null;
                }
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "production_import_stale_review",
                        message: "Stale review",
                    },
                });
            }
            active = makeReview(10, 3, "end", 30);
            return route.fulfill({ json: active });
        }
        if (url.endsWith("/confirm/")) {
            confirmed.push({
                url,
                body: route.request().postDataJSON() as Record<string, unknown>,
            });
            active = makeReview(
                active.id,
                active.review_version,
                "end",
                0,
                "queued",
            );
            return route.fulfill({ json: active });
        }
        if (holdNextGet) {
            holdNextGet = false;
            const snapshot = active;
            heldGetStarted = true;
            await new Promise<void>((resolve) => {
                releaseHeldGet = resolve;
            });
            return route.fulfill({ json: { active: snapshot, latest: null } });
        }
        return route.fulfill({ json: { active, latest: null } });
    });

    await openPlant(page, "Production");
    const readings = page.getByTestId("timestamp-edge-readings");
    const endBtn = readings.getByRole("button", { name: /11:45–12:00/ });
    const startBtn = readings.getByRole("button", { name: /12:00–12:15/ });
    const confirmBtn = page.getByRole("button", {
        name: "Confirm upload",
        exact: true,
    });
    await expect(startBtn).toHaveAttribute("aria-pressed", "true");

    // 1. Start a delayed GET carrying version 2 via reconnect refetch, then succeed with answers/ returning version 3, then finish delayed GET.
    await page.waitForTimeout(2100);
    holdNextGet = true;
    await page.evaluate(() => {
        window.dispatchEvent(new Event("offline"));
        window.dispatchEvent(new Event("online"));
    });
    await expect.poll(() => heldGetStarted).toBe(true);

    await endBtn.click();
    await expect(endBtn).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("import-daylight-offset")).toContainText(
        "+30",
    );

    releaseHeldGet();
    await page.waitForTimeout(150);
    await expect(endBtn).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("import-daylight-offset")).toContainText(
        "+30",
    );

    // 2. Network error on answers/ holds confirmation disabled while post-error reload is in flight.
    failNextAnswers = "network";
    holdNextGet = true;
    heldGetStarted = false;
    await startBtn.click();
    await expect.poll(() => heldGetStarted).toBe(true);
    await expect(confirmBtn).toBeDisabled();
    releaseHeldGet();
    await expect(confirmBtn).toBeEnabled();

    // 3. 409 on job 10 version 3 must NOT lock a replacement job 11 that also starts at version 3.
    failNextAnswers = "stale";
    nextGetJob = makeReview(11, 3, "end", 0);
    await startBtn.click();
    await expect(page.locator("#production-import")).toContainText(
        "meter-11.xlsx",
    );
    await expect(confirmBtn).toBeEnabled();
    await confirmBtn.click();
    await expect.poll(() => confirmed.length).toBe(1);
    expect(confirmed[0]?.url).toContain("/imports/11/confirm/");
    expect(confirmed[0]?.body).toEqual({ review_version: 3 });
});
