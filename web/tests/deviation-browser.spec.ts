import { strFromU8, strToU8, unzipSync, zipSync } from "fflate";
import { readBundle } from "../src/lib/content/store";
import { deviationPath } from "../src/lib/deviation-metadata";
import { daysInMonth, type PriceRow } from "../src/lib/market-month";
import { workbookBlob } from "../src/lib/workbook";
import { accessibilityViolations } from "./support/accessibility";
import { productionServer } from "./support/server";
import { expect, instant, test } from "./support/test";
import { downloadedRows } from "./support/workbook";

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
            const paste = page.locator("#paste");
            const rows = Array<string>(744).fill("1\t1\t1");
            rows[0] = marker + "\t3\t1";
            await paste.evaluate((el, text) => {
                const ta = el as HTMLTextAreaElement;
                Object.getOwnPropertyDescriptor(
                    HTMLTextAreaElement.prototype,
                    "value",
                )!.set!.call(ta, text);
                ta.dispatchEvent(new Event("input", { bubbles: true }));
            }, rows.join("\n"));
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
    await expect(page.getByText(/1 .+ 10:00–11:00/)).toBeVisible();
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
