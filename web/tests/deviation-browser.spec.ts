import { strFromU8, strToU8, unzipSync, zipSync } from "fflate";
import { readBundle } from "../src/lib/content/store";
import { deviationPath } from "../src/lib/deviation-metadata";
import { daysInMonth, type PriceRow } from "../src/lib/market-month";
import { shiftDay } from "../src/lib/format/time";
import { workbookBlob } from "../src/lib/workbook";
import { accessibilityViolations } from "./support/accessibility";
import { productionServer } from "./support/server";
import { expect, instant, test, type Page } from "./support/test";
import { downloadedPairs, downloadedRows } from "./support/workbook";

function market(
    month: string,
    price: PriceRow = ["1000", "1000", "deficit"],
    checked = instant.toISOString(),
) {
    return {
        month,
        rules: readBundle().ruleData.rules,
        checked,
        servedAt: checked,
        settled: false,
        rows: Array<PriceRow>(daysInMonth(month) * 24).fill(price),
    };
}

// As a paste arrives: whole and in one event. Typing it in takes the browser seconds.
async function pasteRows(page: Page, rows: string[]) {
    await page.locator("#paste").evaluate((element, text) => {
        const area = element as HTMLTextAreaElement;
        Object.getOwnPropertyDescriptor(
            HTMLTextAreaElement.prototype,
            "value",
        )!.set!.call(area, text);
        area.dispatchEvent(new Event("input", { bubbles: true }));
    }, rows.join("\n"));
}

for (const language of ["tr", "en"] as const)
    for (const width of [390, 1440]) {
        test(`face, sliders, template round trip, gaps and Excel in ${language} at ${width}`, async ({
            page,
        }) => {
            const tr = language === "tr";
            const path = deviationPath[language];
            const marker = "817234.123456";
            const name = "private-2097846";
            await page.route("**/market-month/*/", (route) => {
                const month = new URL(route.request().url()).pathname.split(
                    "/",
                )[2]!;
                const data = market(month);
                if (month === "2026-11") data.settled = true;
                return route.fulfill({ json: data });
            });
            await page.setViewportSize({ width, height: 900 });
            await page.goto(path);

            await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
                "href",
                "https://pyracast.app" + path,
            );
            await expect(
                page.getByText(tr ? "Örnek toplam" : "Example total"),
            ).toBeVisible();
            const output = page.locator("main output").first();
            await expect(output).toBeVisible();
            await expect(page.getByText("Dönem")).toHaveCount(0);
            await expect(
                page.getByRole("radio", {
                    name: tr ? "Depolamalı GES" : "Storage-backed solar",
                }),
            ).toHaveCount(0);

            const daySlider = page.getByRole("slider", {
                name: tr ? "Gün" : "Day",
            });
            const hourSlider = page.getByRole("slider", {
                name: tr ? "Saat" : "Hour",
            });
            await expect(daySlider).toBeVisible();
            await expect(hourSlider).toBeVisible();

            const dayBefore = await daySlider.getAttribute("aria-valuetext");
            await daySlider.focus();
            await page.keyboard.press("ArrowRight");
            await expect(daySlider).not.toHaveAttribute(
                "aria-valuetext",
                dayBefore ?? "",
            );
            const hourBefore = await hourSlider.getAttribute("aria-valuetext");
            await hourSlider.focus();
            await page.keyboard.press("ArrowRight");
            await expect(hourSlider).not.toHaveAttribute(
                "aria-valuetext",
                hourBefore ?? "",
            );

            await expect(
                page.locator(
                    `a[href="${tr ? "/tr/proof-request/" : "/proof-request/"}"]`,
                ),
            ).toBeVisible();

            const monthSelect = page.getByRole("combobox", {
                name: tr ? "Ay" : "Month",
            });
            await monthSelect.selectOption("2026-10");
            await expect(output).toBeVisible();

            const tplDownload = page.waitForEvent("download");
            await page
                .getByRole("button", {
                    name: tr
                        ? "Excel şablonunu indir"
                        : "Download Excel template",
                })
                .click();
            const tplSaved = await tplDownload;
            const tplRows = await downloadedRows(tplSaved);
            expect(tplRows).toHaveLength(745);
            expect(tplRows[0]).toEqual(
                tr
                    ? ["Saat", "Satış (MWh)", "KGÜP (MWh)", "Üretim (MWh)"]
                    : ["Hour", "Sale (MWh)", "KGÜP (MWh)", "Output (MWh)"],
            );

            const fileInput = page.locator('input[type="file"]');
            const blob = await workbookBlob({
                name: "Data",
                columns: ["moment", "number", "number", "number"],
                header: tr
                    ? ["Saat", "Satış (MWh)", "KGÜP (MWh)", "Üretim (MWh)"]
                    : ["Hour", "Sale (MWh)", "KGÜP (MWh)", "Output (MWh)"],
                rows: Array.from({ length: 24 }, (_, i) =>
                    i === 3
                        ? [
                              {
                                  kind: "moment" as const,
                                  wall: `2026-10-01T${String(i).padStart(2, "0")}:00:00`,
                                  offset: null,
                              },
                              null,
                              null,
                              null,
                          ]
                        : [
                              {
                                  kind: "moment" as const,
                                  wall: `2026-10-01T${String(i).padStart(2, "0")}:00:00`,
                                  offset: null,
                              },
                              {
                                  kind: "number" as const,
                                  value: i === 0 ? Number(marker) : 2,
                              },
                              { kind: "number" as const, value: 3 },
                              { kind: "number" as const, value: 1 },
                          ],
                ),
            });
            await fileInput.setInputFiles({
                name: name + ".xlsx",
                mimeType: blob.type,
                buffer: Buffer.from(await blob.arrayBuffer()),
            });
            await expect(
                page.getByText(tr ? "23 saatin toplamı" : "Total of 23 hours"),
            ).toBeVisible();
            await expect(
                page.getByText(tr ? /2–31 Ekim/ : /2–31 October/),
            ).toBeVisible();
            const validTotal = await output.textContent();

            await page
                .locator("summary")
                .filter({ hasText: /KÜPST:/ })
                .click();
            const faultBox = page.getByRole("checkbox", {
                name: tr ? /30 veya daha fazla/ : /30 or more fault/,
            });
            await expect(faultBox).toBeVisible();
            await faultBox.check();
            await expect(output).not.toHaveText(validTotal ?? "");
            await page
                .getByRole("radio", {
                    name: tr ? "Depolamalı GES" : "Storage-backed solar",
                })
                .check();
            await expect(faultBox).toHaveCount(0);
            await page
                .getByRole("radio", {
                    name: tr ? "Lisanslı GES" : "Licensed solar",
                })
                .check();
            await faultBox.uncheck();

            const archive = unzipSync(new Uint8Array(await blob.arrayBuffer()));
            const sheetXml = "xl/worksheets/sheet1.xml";
            archive[sheetXml] = strToU8(
                strFromU8(archive[sheetXml]!).replace(
                    "<v>" + marker + "</v>",
                    "<f>1+1</f><v>" + marker + "</v>",
                ),
            );
            await fileInput.setInputFiles({
                name: name + "-bad.xlsx",
                mimeType: blob.type,
                buffer: Buffer.from(zipSync(archive)),
            });
            await expect(page.locator('main p[role="alert"]')).toContainText(
                tr ? /formül yerine/i : /instead of formulas/i,
            );
            await expect(output).toHaveText(validTotal ?? "");

            const exportDownload = page.waitForEvent("download");
            await page
                .getByRole("button", {
                    name: tr
                        ? "Sonucu Excel'e indir"
                        : "Download result in Excel",
                })
                .first()
                .click();
            const saved = await exportDownload;
            const hours = await downloadedRows(saved);
            expect(hours[0]).toEqual(
                tr
                    ? [
                          "Tarih",
                          "Saat",
                          "Satış (MWh)",
                          "KGÜP (MWh)",
                          "Üretim (MWh)",
                          "Satıştan sapma (TL)",
                          "Plandan sapma (TL)",
                          "Toplam (TL)",
                          "Eksik",
                      ]
                    : [
                          "Date",
                          "Hour",
                          "Sale (MWh)",
                          "KGÜP (MWh)",
                          "Output (MWh)",
                          "Deviation from sale (TL)",
                          "Deviation from plan (TL)",
                          "Total (TL)",
                          "Missing",
                      ],
            );
            expect(hours[1]![2]).toBe(Number(marker));
            expect(hours[4]!.slice(2, 8)).toEqual(Array(6).fill(null));
            expect(hours[5]!.slice(2, 8)).toEqual([2, 3, 1, 60, 88, 148]);

            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
            if (width === 390) {
                expect(await accessibilityViolations(page)).toEqual([]);
                await page.setViewportSize({ width: 360, height: 800 });
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(360);
            }
        });

        test(`private paste, cross-month switch and recovery in ${language} at ${width}`, async ({
            page,
            context,
        }) => {
            const tr = language === "tr";
            const path = deviationPath[language];
            const marker = "817234.123456";
            const name = "private-2097846";
            const requests: Promise<string>[] = [];
            const paths: string[] = [];
            context.on("request", (request) => {
                const url = new URL(request.url());
                paths.push(url.pathname);
                requests.push(
                    request
                        .allHeaders()
                        .then((headers) =>
                            JSON.stringify([
                                request.url(),
                                headers,
                                request.postData(),
                            ]),
                        ),
                );
            });
            await page.route("**/market-month/*/", (route) => {
                const month = new URL(route.request().url()).pathname.split(
                    "/",
                )[2]!;
                return route.fulfill({ json: market(month) });
            });
            await page.setViewportSize({ width, height: 900 });
            await page.goto(path);
            const monthSelect = page.getByRole("combobox", {
                name: tr ? "Ay" : "Month",
            });
            await monthSelect.selectOption("2026-10");
            const output = page.locator("main output").first();
            await expect(output).toBeVisible();
            await page.waitForLoadState("networkidle");
            const warm = paths.length;

            await page
                .locator("summary")
                .filter({
                    hasText: tr ? "Excel'den yapıştırın" : "Paste from Excel",
                })
                .click();
            const rows = Array<string>(744).fill("1\t1\t1");
            rows[0] = marker + "\t3\t1";
            await pasteRows(page, rows);
            await expect(
                page.getByText(tr ? "Sizin rakamlarınız" : "Your figures", {
                    exact: true,
                }),
            ).toBeVisible();
            expect(paths.slice(warm)).toEqual([]);

            await page.locator('input[type="file"]').setInputFiles({
                name: name + ".csv",
                mimeType: "text/csv",
                buffer: Buffer.from(
                    (tr
                        ? "Saat;Satış;KGÜP;Üretim\n"
                        : "Hour;Sale;KGÜP;Output\n") +
                        "01.11.2026 14:00;2;3;1\n01.11.2026 15:00;2;3;\n",
                ),
            });
            await expect(monthSelect).toHaveValue("2026-11");
            await expect(
                page.getByText(
                    tr
                        ? "Dosyanız Kasım 2026 için, ay buna göre değişti."
                        : "Your file is for November 2026, so the month changed.",
                ),
            ).toBeVisible();
            await expect(output).toHaveText("148 TL");

            await page
                .getByRole("button", {
                    name: tr ? "Sil, örneğe dön" : "Remove, back to example",
                })
                .click();
            await expect(
                page.getByText(
                    tr
                        ? "Ekim 2026 dosyanız duruyor."
                        : "Your October 2026 file is still here.",
                ),
            ).toBeVisible();
            await page
                .getByRole("button", { name: tr ? "Aç" : "Open", exact: true })
                .click();
            await expect(monthSelect).toHaveValue("2026-10");
            await expect(
                page.getByText(tr ? "Sizin rakamlarınız" : "Your figures", {
                    exact: true,
                }),
            ).toBeVisible();

            expect(
                await page.evaluate(async () =>
                    JSON.stringify([
                        localStorage,
                        sessionStorage,
                        document.cookie,
                        location.hash,
                        await indexedDB.databases(),
                    ]),
                ),
            ).not.toMatch(/817234|2097846/);
            await page.goto(tr ? "/tr/" : "/");
            await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
            const traffic = (await Promise.all(requests)).join("\n");
            expect(traffic).not.toMatch(/817234|2097846/);
            if (productionServer)
                expect(
                    paths.filter(
                        (p) =>
                            p !== path &&
                            p !== "/" &&
                            p !== "/tr/" &&
                            !/^\/(?:_next\/static\/|identity\/|solar\/|market-month\/\d{4}-\d{2}\/$|icon\.svg)/.test(
                                p,
                            ),
                    ),
                ).toEqual([]);
        });
    }

for (const language of ["tr", "en"] as const) {
    test(`retained result survives failed quiet refresh and updates on verified correction in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        let mode: "initial" | "fail" | "corrected" = "initial";
        let refreshRequests = 0;

        await page.route("**/market-month/*/", (route) => {
            const month = new URL(route.request().url()).pathname.split(
                "/",
            )[2]!;
            refreshRequests++;
            if (mode === "fail") return route.fulfill({ status: 503 });
            const price: PriceRow =
                mode === "corrected"
                    ? ["2000", "2000", "deficit"]
                    : ["1000", "1000", "deficit"];
            const ts =
                mode === "corrected"
                    ? "2026-11-12T12:00:00Z"
                    : instant.toISOString();
            return route.fulfill({ json: market(month, price, ts) });
        });

        await page.goto(deviationPath[language]);
        const monthSelect = page.getByRole("combobox", {
            name: tr ? "Ay" : "Month",
        });
        await monthSelect.selectOption("2026-10");
        await expect(page.locator("main output").first()).toBeVisible();

        const csv =
            (tr ? "Saat;Satış;KGÜP;Üretim\n" : "Hour;Sale;KGÜP;Output\n") +
            "01.10.2026 12:00;2;3;1\n";
        await page.locator('input[type="file"]').setInputFiles({
            name: "ekim.csv",
            mimeType: "text/csv",
            buffer: Buffer.from(csv),
        });
        const output = page.locator("main output").first();
        await expect(output).toHaveText("148 TL");
        const beforeRefresh = refreshRequests;

        mode = "fail";
        await page.clock.fastForward(16 * 60_000);
        await expect.poll(() => refreshRequests).toBeGreaterThan(beforeRefresh);
        await expect(output).toHaveText("148 TL");
        await expect(
            page.getByRole("button", {
                name: tr ? "Yeniden dene" : "Try again",
            }),
        ).toHaveCount(0);
        const dl = page.waitForEvent("download");
        await page
            .getByRole("button", {
                name: tr ? "Sonucu Excel'e indir" : "Download result in Excel",
            })
            .first()
            .click();
        expect((await downloadedRows(await dl))[13]![7]).toBe(148);

        mode = "corrected";
        await page.clock.fastForward(61_000);
        await expect(output).toHaveText("296 TL");
    });
}

for (const offset of [-10, 25]) {
    test(`quiet refresh timing ignores a device clock offset of ${offset} minutes`, async ({
        page,
    }) => {
        let count = 0;
        await page.clock.setSystemTime(
            new Date(instant.getTime() + offset * 60_000),
        );
        await page.route("**/market-month/*/", (route) => {
            count++;
            const month = new URL(route.request().url()).pathname.split(
                "/",
            )[2]!;
            return route.fulfill({ json: market(month) });
        });
        await page.goto(deviationPath.en);
        await expect(page.locator("main output").first()).toBeVisible();
        const afterLoad = count;
        await page.clock.fastForward(14 * 60_000);
        expect(count).toBe(afterLoad);
        await page.clock.fastForward(61_000);
        await expect.poll(() => count).toBeGreaterThan(afterLoad);
        await expect(page.locator("main output").first()).toBeVisible();
    });
}

for (const language of ["tr", "en"] as const)
    test(`a month that has just begun says it has no prices yet in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        let begun = "";
        await page.route("**/market-month/*/", (route) => {
            const month = new URL(route.request().url()).pathname.split(
                "/",
            )[2]!;
            return month === begun
                ? route.fulfill({ status: 404, json: { awaited: month } })
                : route.fulfill({ json: market(month) });
        });
        await page.goto(deviationPath[language]);
        const select = page.locator("#month-select");
        const first = select.locator("option").first();
        begun = (await first.getAttribute("value"))!;
        const name = await first.textContent();
        await select.selectOption(begun);
        const notice = page.getByText(
            tr
                ? `${name} fiyatları henüz yok.`
                : `There are no prices for ${name} yet.`,
        );
        await expect(notice).toBeVisible();
        await expect(page.locator('main p[role="alert"]')).toHaveCount(0);
        begun = "";
        await page
            .getByRole("button", { name: tr ? "Yeniden dene" : "Try again" })
            .click();
        await expect(page.locator("main output").first()).toBeVisible();
        await expect(notice).toHaveCount(0);
    });

test("a month without prices is asked for again when chosen again, and a foreign 404 is a failure", async ({
    page,
}) => {
    let answer: "awaited" | "other month" | "page" | "prices" = "awaited";
    let begun = "";
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        if (month !== begun || answer === "prices")
            return route.fulfill({ json: market(month) });
        if (answer === "page")
            return route.fulfill({ status: 404, body: "<h1>Not found</h1>" });
        return route.fulfill({
            status: 404,
            json: { awaited: answer === "awaited" ? month : "2025-01" },
        });
    });
    await page.goto(deviationPath.en);
    const select = page.locator("#month-select");
    begun = (await select.locator("option").first().getAttribute("value"))!;
    const notice = page.getByText(/There are no prices for .+ yet\./);
    const alert = page.locator('main p[role="alert"]');
    const again = async () => {
        await select.selectOption("2026-10");
        await expect(page.locator("main output").first()).toBeVisible();
        await select.selectOption(begun);
    };
    await again();
    await expect(notice).toBeVisible();
    for (answer of ["page", "other month"] as const) {
        await again();
        await expect(alert).toContainText("Prices are not available right now");
        await expect(notice).toHaveCount(0);
    }
    answer = "prices";
    await again();
    await expect(alert).toHaveCount(0);
    await expect(page.locator("main output").first()).toBeVisible();
});

test("initial price failure recovers via Retry without losing an opened file, and current-month unpublished tail stays blank", async ({
    page,
}) => {
    let failed = true;
    let runningMonth = "";
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        if (failed) return route.fulfill({ status: 503 });
        const data = market(month);
        if (month === runningMonth) {
            data.rows[10] = ["1000", null, "deficit"];
            for (let i = 240; i < data.rows.length; i++)
                data.rows[i] = ["1000", null, null];
        }
        return route.fulfill({ json: data });
    });
    await page.goto(deviationPath.en);
    const monthSelect = page.getByRole("combobox", { name: "Month" });
    runningMonth = (await monthSelect
        .locator("option")
        .first()
        .getAttribute("value"))!;
    const retry = page.getByRole("button", { name: "Try again" });
    await expect(retry).toBeVisible();
    await page.locator('input[type="file"]').setInputFiles({
        name: "own.csv",
        mimeType: "text/csv",
        buffer: Buffer.from("Hour;Sale;KGÜP;Output\n01.10.2026 00:00;2;3;1\n"),
    });
    await expect(monthSelect).toHaveValue("2026-10");
    await expect(retry).toBeVisible();
    failed = false;
    await retry.click();
    await expect(page.locator("main output").first()).toHaveText("148 TL");

    await monthSelect.selectOption(runningMonth);
    await expect(page.getByText("1 hour left out")).toBeVisible();
    await expect(
        page.getByRole("button", { name: /^1 .+ 10:00–11:00$/ }),
    ).toBeVisible();
});

test("ambiguous decimal keeps previous result until confirmed, and superseded slow file cannot overwrite paste", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        return route.fulfill({ json: market(month) });
    });
    await page.goto(deviationPath.en);
    const output = page.locator("main output").first();
    await expect(output).toBeVisible();
    const exampleTotal = await output.textContent();

    await page
        .locator("summary")
        .filter({ hasText: "Paste from Excel" })
        .click();
    await page.locator("#paste").fill("2026-10-01 04:00;12.500;3;1");
    const check = page.getByRole("checkbox", {
        name: /is the decimal separator/,
    });
    await expect(check).toBeVisible();
    await expect(output).toHaveText(exampleTotal ?? "");
    await check.focus();
    await page.keyboard.press("Space");
    await expect(output).toHaveText("778 TL");

    await page.evaluate(() => {
        File.prototype.arrayBuffer = async function () {
            await new Promise<void>((resolve) =>
                document.addEventListener("resumeFile", () => resolve(), {
                    once: true,
                }),
            );
            const bytes = await Blob.prototype.arrayBuffer.call(this);
            document.dispatchEvent(new Event("readFile"));
            return bytes;
        };
    });
    await page.locator('input[type="file"]').setInputFiles({
        name: "late.csv",
        mimeType: "text/csv",
        buffer: Buffer.from("2026-10-01 00:00;9;9;0"),
    });
    await expect(page.getByText("Reading…")).toBeVisible();
    await page.getByRole("button", { name: "Remove, back to example" }).click();
    await page
        .locator("summary")
        .filter({ hasText: "Paste from Excel" })
        .click();
    await page.locator("#paste").fill("2026-10-02 02:00;2;3;1");
    await page.evaluate(
        () =>
            new Promise<void>((resolve) => {
                document.addEventListener("readFile", () => resolve(), {
                    once: true,
                });
                document.dispatchEvent(new Event("resumeFile"));
            }),
    );
    await expect(output).toHaveText("148 TL");
});

const english = "Hour;Sale;KGÜP;Output\n";

async function openCsv(page: Page, text: string) {
    await page.locator('input[type="file"]').setInputFiles({
        name: "own.csv",
        mimeType: "text/csv",
        buffer: Buffer.from(english + text),
    });
}

async function openPaste(page: Page) {
    await page
        .locator("summary")
        .filter({ hasText: "Paste from Excel" })
        .click();
}

async function exportedFacts(page: Page) {
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download result in Excel" })
        .first()
        .click();
    return downloadedPairs(await download, 2);
}

test("each month keeps its own plant and fault tier until its figures are removed", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        return route.fulfill({ json: market(month) });
    });
    await page.goto(deviationPath.en);
    const month = page.getByRole("combobox", { name: "Month" });
    const output = page.locator("main output").first();
    const manyIn2026 = page.getByRole("checkbox", {
        name: "30 or more fault entries this month",
    });
    const manyIn2025 = page.getByRole("checkbox", {
        name: "40 or more fault entries this month",
    });

    await openCsv(page, "01.11.2026 14:00;2;3;1\n");
    await expect(month).toHaveValue("2026-11");
    await expect(output).toHaveText("148 TL");
    await page.locator("summary").filter({ hasText: "KÜPST:" }).click();
    await manyIn2026.check();
    await expect(output).toHaveText("201 TL");

    await openCsv(page, "01.06.2025 14:00;2;3;1\n");
    await expect(month).toHaveValue("2025-06");
    await expect(manyIn2025).not.toBeChecked();
    await expect(output).toHaveText("81 TL");

    await month.selectOption("2026-11");
    await expect(manyIn2026).toBeChecked();
    await expect(output).toHaveText("201 TL");
    expect(await exportedFacts(page)).toMatchObject({
        "Fault entries this month": "30 or more",
        "2026-11 · Subtotal · Total (TL)": 200.8,
    });
    await manyIn2026.uncheck();
    await expect(output).toHaveText("148 TL");
    expect(await exportedFacts(page)).toMatchObject({
        "Fault entries this month": "29 or fewer",
        "2026-11 · Subtotal · Total (TL)": 148,
    });

    await month.selectOption("2025-06");
    await manyIn2025.check();
    await expect(output).toHaveText("115 TL");
    await month.selectOption("2026-11");
    await expect(manyIn2026).not.toBeChecked();
    await page.getByRole("radio", { name: "Storage-backed solar" }).check();
    await month.selectOption("2025-06");
    await expect(
        page.getByRole("radio", { name: "Licensed solar" }),
    ).toBeChecked();
    await expect(output).toHaveText("115 TL");
    expect(await exportedFacts(page)).toMatchObject({
        "Fault entries this month": "40 or more",
    });

    await page.getByRole("button", { name: "Remove, back to example" }).click();
    await openCsv(page, "01.06.2025 14:00;2;3;1\n");
    await expect(output).toHaveText("81 TL");
    await month.selectOption("2026-11");
    await page.locator("summary").filter({ hasText: "KÜPST:" }).click();
    await expect(
        page.getByRole("radio", { name: "Storage-backed solar" }),
    ).toBeChecked();
});

test("a rejected or unconfirmed draft waits in the month it was pasted for", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        return route.fulfill({ json: market(month) });
    });
    await page.goto(deviationPath.en);
    const month = page.getByRole("combobox", { name: "Month" });
    const paste = page.locator("#paste");
    const alert = page.locator('main p[role="alert"]');
    const own = page.getByText("Your figures", { exact: true });
    await month.selectOption("2026-09");
    const rows = Array<string>(720).fill("2;2;1");
    rows[0] = "2;-2;1";
    await openPaste(page);
    await pasteRows(page, rows);
    await expect(alert).toHaveText("Row 1, column 2: KGÜP cannot be negative.");

    await month.selectOption("2026-11");
    await openPaste(page);
    await expect(paste).toHaveValue("");
    await expect(alert).toHaveCount(0);
    rows[0] = "12.500;2;1";
    await pasteRows(page, rows);
    const confirm = page.getByRole("checkbox", {
        name: "“.” is the decimal separator",
    });
    await expect(confirm).toBeVisible();

    // A dated file for another month is a new entry and leaves both drafts where they are.
    await openCsv(page, "01.10.2026 14:00;2;3;1\n");
    await expect(month).toHaveValue("2026-10");
    await expect(own).toBeVisible();
    await expect(confirm).toHaveCount(0);

    await month.selectOption("2026-09");
    await expect(paste).toBeVisible();
    await expect(paste).toHaveValue(/^2;-2;1\n/);
    await expect(alert).toHaveText("Row 1, column 2: KGÜP cannot be negative.");
    rows[0] = "2;2;1";
    await pasteRows(page, rows);
    await expect(
        page.getByText("September 2026, 720 hours read"),
    ).toBeVisible();

    await month.selectOption("2026-11");
    await expect(own).toHaveCount(0);
    await confirm.focus();
    await page.keyboard.press("Space");
    await expect(page.getByText("November 2026, 720 hours read")).toBeVisible();
});

test("a file still being read when the month is changed cannot switch it back", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        return route.fulfill({ json: market(month) });
    });
    await page.goto(deviationPath.en);
    const month = page.getByRole("combobox", { name: "Month" });
    await month.selectOption("2026-09");
    await page.evaluate(() => {
        File.prototype.arrayBuffer = async function () {
            await new Promise<void>((resolve) =>
                document.addEventListener("resumeFile", () => resolve(), {
                    once: true,
                }),
            );
            const bytes = await Blob.prototype.arrayBuffer.call(this);
            setTimeout(() => document.dispatchEvent(new Event("readFile")));
            return bytes;
        };
    });
    await openCsv(page, "01.11.2026 14:00;2;3;1\n");
    await expect(page.getByText("Reading…")).toBeVisible();
    await month.selectOption("2026-10");
    await expect(page.getByText("Reading…")).toHaveCount(0);
    await page.evaluate(
        () =>
            new Promise<void>((resolve) => {
                document.addEventListener("readFile", () => resolve(), {
                    once: true,
                });
                document.dispatchEvent(new Event("resumeFile"));
            }),
    );
    await expect(month).toHaveValue("2026-10");
    await expect(page.getByText("Example total")).toBeVisible();
    await expect(month.locator("option", { hasText: "your file" })).toHaveCount(
        0,
    );
});

test("prices keep their age while another month is open", async ({ page }) => {
    let mode: "first" | "fail" | "corrected" = "first";
    const asked: string[] = [];
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        asked.push(month);
        if (mode === "fail") return route.fulfill({ status: 503 });
        return route.fulfill({
            json: market(
                month,
                mode === "corrected"
                    ? ["2000", "2000", "deficit"]
                    : ["1000", "1000", "deficit"],
            ),
        });
    });
    const november = () => asked.filter((m) => m === "2026-11").length;
    await page.goto(deviationPath.en);
    const month = page.getByRole("combobox", { name: "Month" });
    const output = page.locator("main output").first();
    await openCsv(page, "01.11.2026 14:00;2;3;1\n");
    await expect(output).toHaveText("148 TL");
    const loaded = november();

    // Ten minutes away and back: nothing is due yet, and the visit does not restart the wait.
    await month.selectOption("2026-10");
    await expect(page.getByText("Example total")).toBeVisible();
    await page.clock.fastForward(10 * 60_000);
    await month.selectOption("2026-11");
    await expect(output).toHaveText("148 TL");
    expect(november()).toBe(loaded);
    mode = "fail";
    await page.clock.fastForward(5 * 60_000 + 1000);
    await expect.poll(november).toBe(loaded + 1);

    // Overdue on return: asked at once, and a failure leaves the dated result and its file.
    await month.selectOption("2026-10");
    await page.clock.fastForward(30_000);
    await month.selectOption("2026-11");
    await expect.poll(november).toBe(loaded + 2);
    await expect(output).toHaveText("148 TL");
    await expect(page.getByRole("button", { name: "Try again" })).toHaveCount(
        0,
    );
    expect(await exportedFacts(page)).toMatchObject({
        "2026-11 · Subtotal · Total (TL)": 148,
        Source: "EPİAŞ Transparency Platform, 10 November 2026",
    });

    await month.selectOption("2026-10");
    mode = "corrected";
    await month.selectOption("2026-11");
    await expect(output).toHaveText("296 TL");
});

test("a page left open follows the server into the next month", async ({
    page,
}) => {
    let servedAt = instant.toISOString();
    let running = "";
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        const data = market(month, undefined, servedAt);
        if (month === running)
            data.rows.splice(-2, 2, ["1000", null, null], ["1000", null, null]);
        return route.fulfill({ json: data });
    });
    await page.goto(deviationPath.en);
    const month = page.getByRole("combobox", { name: "Month" });
    const newest = month.locator("option").first();
    running = (await newest.getAttribute("value"))!;
    const next = shiftDay(running + "-28", 5).slice(0, 7);
    const midnight = Date.parse(next + "-01T00:00+03:00");
    servedAt = new Date(midnight - 10 * 60_000).toISOString();
    await month.selectOption(running);
    await expect(page.getByText(/^Total of \d+ hours$/)).toBeVisible();
    await expect(page.getByText(/left out/)).toHaveCount(0);

    // Past midnight in Istanbul: the ended month has gaps, the new one takes files.
    servedAt = new Date(midnight + 5 * 60_000).toISOString();
    await page.clock.fastForward(16 * 60_000);
    await expect(page.getByText("2 hours left out")).toBeVisible();
    await expect(newest).toHaveAttribute("value", next);
    await openCsv(page, `${next}-01 14:00;2;3;1\n`);
    await expect(month).toHaveValue(next);
    await expect(page.getByText("1 hour read")).toBeVisible();
});

test("a wrong file leaves the question about a waiting paste in sight", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        return route.fulfill({ json: market(month) });
    });
    await page.goto(deviationPath.en);
    await page.getByRole("combobox", { name: "Month" }).selectOption("2026-11");
    await openPaste(page);
    const rows = Array<string>(720).fill("2;2;1");
    rows[0] = "12.500;2;1";
    await pasteRows(page, rows);
    const question = page.getByRole("checkbox", {
        name: "“.” is the decimal separator",
    });
    await expect(question).toBeVisible();
    await openCsv(page, "01.11.2026 14:00;a;3;1\n");
    await expect(page.locator('main p[role="alert"]')).toHaveText(
        "Row 2, column 2: “a” is not a number.",
    );
    await expect(question).toBeVisible();
    await question.focus();
    await page.keyboard.press("Space");
    await expect(page.getByText("November 2026, 720 hours read")).toBeVisible();
    await expect(page.locator('main p[role="alert"]')).toHaveCount(0);
});

test("the costliest hour is reachable however small its energy", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        return route.fulfill({
            json: market(month, ["3633.99", "2600", "surplus"]),
        });
    });
    await page.goto(deviationPath.en);
    const month = page.getByRole("combobox", { name: "Month" });
    await month.selectOption("2026-11");
    await openPaste(page);
    const rows = Array<string>(720).fill("0;0;0");
    rows[0] = "0;0;-0.0005";
    await pasteRows(page, rows);
    await expect(page.getByText("Your figures", { exact: true })).toBeVisible();
    const hour = page.getByRole("slider", { name: "Hour" });
    await expect(hour).toHaveAttribute(
        "aria-valuetext",
        "00:00–01:00, 0.15 TL",
    );
    const day = page.getByRole("slider", { name: "Day" });
    await day.fill("4");
    await expect(day).toHaveAttribute("aria-valuetext", /^5 November/);
    await page.getByRole("button", { name: /^1 Nov 00:00–01:00/ }).click();
    await expect(day).toHaveAttribute("aria-valuetext", /^1 November/);
    await expect(hour).toHaveAttribute(
        "aria-valuetext",
        "00:00–01:00, 0.15 TL",
    );
});

test("the day table tells a missing output from a measured zero", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        return route.fulfill({ json: market(month) });
    });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(deviationPath.en);
    await openCsv(page, "01.11.2026 14:00;2;2;1\n03.11.2026 14:00;0;0;0\n");
    await page
        .locator("summary")
        .filter({ hasText: "Table of 30 days" })
        .click();
    const row = (day: string) =>
        page.getByRole("row").filter({
            has: page.getByRole("button", { name: day, exact: true }),
        });
    await expect(row("1 November").getByRole("cell")).toHaveText([
        "1.00",
        "60",
        "42",
        "102",
        "23",
    ]);
    await expect(row("2 November").getByRole("cell")).toHaveText([
        "—",
        "—",
        "—",
        "—",
        "24",
    ]);
    await expect(row("3 November").getByRole("cell")).toHaveText([
        "0.00",
        "0",
        "0",
        "0",
        "23",
    ]);
    await page.setViewportSize({ width: 390, height: 844 });
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
});

test("both mobile menus close on Escape and backdrop click", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    for (const path of Object.values(deviationPath)) {
        await page.goto(path);
        const menu = page.locator("header details[data-mobile-menu]");
        const toggle = menu.locator("summary");
        await toggle.click();
        await expect(menu).toHaveAttribute("open", "");
        await page.keyboard.press("Escape");
        await expect(menu).not.toHaveAttribute("open", "");
        await expect(toggle).toBeFocused();
        await toggle.click();
        await page.mouse.click(190, 810);
        await expect(menu).not.toHaveAttribute("open", "");
    }
});

for (const guide of ["enerji-dengesizligi", "kupst-nedir"])
    for (const width of [1440, 390])
        test(`the month's calculator follows the hour's result: ${guide} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 900 });
            await page.goto(`/tr/rehber/${guide}/`);
            const link = await page
                .getByRole("link", {
                    name: "Günlük ve aylık sapma maliyetini hesapla →",
                })
                .boundingBox();
            const result = await page.locator("#tutar").boundingBox();
            expect(link!.y).toBeGreaterThanOrEqual(result!.y + result!.height);
            expect(link!.height).toBeGreaterThanOrEqual(44);
        });
