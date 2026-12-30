import { unzipSync, zipSync, strFromU8, strToU8 } from "fflate";
import { expect, test, instant } from "./support/test";
import { readBundle } from "../src/lib/content/store";
import { daysInMonth, type PriceRow } from "../src/lib/market-month";
import { deviationPath } from "../src/lib/deviation-metadata";
import { downloadedRows } from "./support/workbook";
import { workbookBlob } from "../src/lib/workbook";
import { accessibilityViolations } from "./support/accessibility";
import { productionServer } from "./support/server";

function market(month: string) {
    return {
        month,
        rules: readBundle().ruleData.rules,
        checked: instant.toISOString(),
        servedAt: instant.toISOString(),
        settled: false,
        rows: Array<PriceRow>(daysInMonth(month) * 24).fill([
            "1000",
            "1000",
            "deficit",
        ]),
    };
}

for (const language of ["tr", "en"] as const)
    for (const width of [390, 1440]) {
        test(`private paste, file, keyboard and Excel in ${language} at ${width}`, async ({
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
            await page.setViewportSize({ width, height: 844 });
            await page.goto(path);
            await expect(page.getByText(/EPİAŞ Şeffaflık/)).toBeVisible();
            await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
                "href",
                "https://pyracast.app" + path,
            );
            const month = page.getByRole("combobox", {
                name: tr ? "Teslim ayı" : "Delivery month",
            });
            await month.selectOption("2026-10");
            await expect(page.getByText(/EPİAŞ Şeffaflık/)).toBeVisible();
            const period = page.getByRole("combobox", {
                name: tr ? "Dönem" : "Period",
            });
            const input = page.locator("#energies");
            await expect(input).toHaveValue("");
            await page.waitForLoadState("networkidle");
            const warm = paths.length;
            const rows = Array<string>(744).fill("1\t1\t1");
            rows[0] = marker + "\t3\t1";
            await input.focus();
            await page.keyboard.insertText(rows.join("\n"));
            const output = page.locator("main output").first();
            await expect(output).toBeVisible();
            await expect(page.getByText(/744\/744/)).toBeVisible();
            await input.fill("1\t-1\t" + marker);
            await expect(
                page.getByText(/Satır 1, sütun 2|Row 1, column 2/),
            ).toBeVisible();
            await expect(output).toHaveCount(0);
            await period.selectOption("2026-10-01");
            await expect(input).toHaveValue("");
            await input.fill("2026-10-01 04:00;12.500;3;1");
            const check = page.getByRole("checkbox", {
                name: /decimal separator|ondalık ayırıcı/,
            });
            await expect(output).toHaveCount(0);
            await check.focus();
            await page.keyboard.press("Space");
            await expect(output).toHaveText(tr ? "778,00 TL" : "778.00 TL");
            expect(paths.slice(warm)).toEqual([]);
            const file = page.locator('input[type="file"]');
            await file.setInputFiles({
                name: name + ".csv",
                mimeType: "text/csv",
                buffer: Buffer.from("2026-10-01 05:00;" + marker + ";1;1"),
            });
            await expect(page.getByText(/2026-10-01 05:00/)).toBeVisible();
            const blob = await workbookBlob({
                name: "Data",
                columns: ["number", "number", "number"],
                header: ["Sold", "Corrected KGÜP", "Output"],
                rows: Array.from({ length: 24 }, (_, i) =>
                    i === 3
                        ? [null, null, null]
                        : [
                              {
                                  kind: "number",
                                  value: i === 0 ? Number(marker) : 2,
                              },
                              { kind: "number", value: 3 },
                              { kind: "number", value: 1 },
                          ],
                ),
            });
            const archive = unzipSync(new Uint8Array(await blob.arrayBuffer()));
            const sheet = "xl/worksheets/sheet1.xml";
            archive[sheet] = strToU8(
                strFromU8(archive[sheet]!).replace(
                    "<v>" + marker + "</v>",
                    "<f>1+1</f><v>" + marker + "</v>",
                ),
            );
            await file.setInputFiles({
                name: name + ".xlsx",
                mimeType: blob.type,
                buffer: Buffer.from(zipSync(archive)),
            });
            await expect(
                page.getByText(/Formül yerine|instead of formulas/),
            ).toBeVisible();
            await expect(output).toHaveCount(0);
            await file.setInputFiles({
                name: name + ".xlsx",
                mimeType: blob.type,
                buffer: Buffer.from(await blob.arrayBuffer()),
            });
            await expect(page.getByText(/23\/24/).first()).toBeVisible();
            const details = page
                .locator("summary")
                .filter({ hasText: "2026-10-01" });
            await details.focus();
            await page.keyboard.press("Enter");
            await expect(
                page.getByText("2026-10-01 03:00").locator(".."),
            ).toContainText(tr ? "Satış" : "Sold");
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
            const download = page.waitForEvent("download");
            await page.getByRole("button", { name: /Excel/ }).click();
            const saved = await download;
            const hours = await downloadedRows(saved);
            expect(hours[1]![2]).toBe(Number(marker));
            expect(hours[4]!.slice(2, 8)).toEqual(Array(6).fill(null));
            expect(hours[5]!.slice(2, 8)).toEqual([2, 3, 1, 60, 88, 148]);
            expect((await downloadedRows(saved, 2)).at(-1)![0]).toContain(
                tr ? "Ara toplam" : "Subtotal",
            );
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
            if (width === 390)
                expect(await accessibilityViolations(page)).toEqual([]);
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
test("retry preserves entries and stale responses never price a new period", async ({
    page,
}) => {
    let failed = true;
    await page.route("**/market-month/*/", (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        const json = market(month);
        if (failed) json.checked = "2025-01-01T00:00:00Z";
        return route.fulfill({ json });
    });
    await page.goto(deviationPath.en);
    const retry = page.getByRole("button", { name: "Retry" });
    await expect(retry).toBeVisible();
    const input = page.locator("#energies");
    await input.fill(
        "2;3;1\n".repeat(
            24 *
                daysInMonth(
                    await page
                        .getByRole("combobox", { name: "Delivery month" })
                        .inputValue(),
                ),
        ),
    );
    failed = false;
    await retry.click();
    await expect(page.locator("main output").first()).toBeVisible();
    await page
        .getByRole("combobox", { name: "Delivery month" })
        .selectOption("2025-02");
    await expect(input).toHaveValue("");
    await input.fill("2025-02-01 00:00;2;3;1");
    await expect(page.getByText(/0\/672/)).toBeVisible();
    await expect(page.locator("main output")).toHaveCount(0);
    await page.clock.fastForward(16 * 60 * 1000);
    await expect(retry).toBeVisible();
    await expect(input).toHaveValue("2025-02-01 00:00;2;3;1");
});

test("a superseded file and a late market response cannot replace current entries", async ({
    page,
}) => {
    let release: () => void = () => {};
    const waiting = new Promise<void>((resolve) => {
        release = resolve;
    });
    await page.route("**/market-month/*/", async (route) => {
        const month = new URL(route.request().url()).pathname.split("/")[2]!;
        if (month === "2025-07") await waiting;
        await route.fulfill({ json: market(month) });
    });
    await page.goto(deviationPath.en);
    const month = page.getByRole("combobox", { name: "Delivery month" });
    await expect(page.getByText(/EPİAŞ Şeffaflık/)).toBeVisible();
    const started = page.waitForRequest("**/market-month/2025-07/");
    await month.selectOption("2025-07");
    await started;
    await month.selectOption("2026-06");
    await expect(page.getByText(/EPİAŞ Şeffaflık/)).toBeVisible();
    release();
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
        buffer: Buffer.from("2026-06-01 00:00;9;9;0"),
    });
    await expect(page.getByText("Reading…")).toBeVisible();
    await page.locator("#energies").fill("2026-06-02 02:00;2;3;1");
    await page.evaluate(
        () =>
            new Promise<void>((resolve) => {
                document.addEventListener("readFile", () => resolve(), {
                    once: true,
                });
                document.dispatchEvent(new Event("resumeFile"));
            }),
    );
    await expect(
        page.getByText("2026-06-02 02:00", { exact: true }),
    ).toBeVisible();
    await expect(page.locator("main output").first()).toHaveText("148.00 TL");
});

for (const offset of [-10, 25]) {
    test(`market expiry ignores a device clock offset of ${offset} minutes`, async ({
        page,
    }) => {
        await page.clock.setSystemTime(
            new Date(instant.getTime() + offset * 60000),
        );
        await page.route("**/market-month/*/", (route) => {
            const month = new URL(route.request().url()).pathname.split(
                "/",
            )[2]!;
            return route.fulfill({ json: market(month) });
        });
        await page.goto(deviationPath.en);
        await expect(page.getByText(/EPİAŞ Şeffaflık/)).toBeVisible();
        await page.clock.fastForward(14 * 60000);
        await expect(page.getByText(/EPİAŞ Şeffaflık/)).toBeVisible();
        await page.clock.fastForward(61000);
        await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
    });
}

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

for (const language of ["en", "tr"] as const) {
    test(`monthly imports keep gaps and the selected plant in the ${language} workbook`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const month = "2026-11";
        await page.route("**/market-month/*/", (route) => {
            const data = market(
                new URL(route.request().url()).pathname.split("/")[2]!,
            );
            data.settled = true;
            return route.fulfill({ json: data });
        });
        await page.goto(deviationPath[language]);
        await page
            .getByRole("combobox", {
                name: tr ? "Teslim ayı" : "Delivery month",
            })
            .selectOption(month);
        await expect(
            page.getByText(
                /Data reviewed after settlement|Uzlaştırma sonrası veriler/,
            ),
        ).toBeVisible();
        const input = page.locator("#energies");
        const error = page.locator('main strong[role="alert"]');
        const file = page.locator('input[type="file"]');
        const download = page.getByRole("button", { name: /Excel/ });
        for (const [text, problem] of [
            ["1;1;1", /24/],
            ["1;2", /sütun|column/],
            ['"open;1;2', /tırnak|quotes/],
            ['"1"x;1;2', /tırnak|quotes/],
            ['1"2;1;2', /tırnak|quotes/],
            ['"1""2";1;2', /7/],
            ["1;2;3\n1;2", /sütun|column/],
            ["Sold;Output;Corrected KGÜP", /sırasını|order/],
            [
                "2026-11-01 01:00;1;2;3\n2026-11-01 01:00;1;2;3",
                /iki kez|duplicate/,
            ],
            ["2026-11-01 00:01;1;2;3", /saat başı|hour start/],
            ["1,2;2.4;1", /ondalık|decimal/],
            ["1;2;-3 MW", /7/],
            ["1;-1;0", /negatif|negative/],
            [";".repeat(5), /sütun|column/],
            ["1;2;3\n".repeat(746), /745/],
        ] as const) {
            await input.fill(text);
            await expect(error).toContainText(problem);
            await expect(download).toHaveCount(0);
        }
        const title = tr
            ? "Saat;Satış  (MWh);Düzeltilmiş KGÜP;Üretim"
            : "Hour;Sold  (MWh);Corrected KGÜP;Output";
        await input.fill(
            title + '\n2026-11-01 03:00;"2,5";3;−1\n2026-11-02 12:00;0;;0',
        );
        const faults = page.getByLabel(
            tr ? "Ay içindeki arıza kaydı" : "Fault entries this month",
        );
        await faults.fill("-1");
        await expect(faults).toHaveAttribute("aria-invalid", "true");
        await expect(download).toHaveCount(0);
        await faults.fill("30");
        await expect(page.locator("main output").first()).toHaveText(
            tr ? "510,80 TL" : "510.80 TL",
        );
        await page
            .getByRole("combobox", { name: tr ? "Santral" : "Plant" })
            .selectOption("storage");
        await expect(faults).toHaveCount(0);
        await expect(page.getByText("1/720", { exact: false })).toBeVisible();
        const pending = page.waitForEvent("download");
        await download.click();
        const saved = await pending;
        const rows = await downloadedRows(saved);
        expect(rows).toHaveLength(721);
        expect(rows[4]!.slice(2, 6)).toEqual([2.5, 3, -1, 210]);
        expect(rows[37]!.slice(2, 8)).toEqual([0, null, 0, null, null, null]);
        const facts = await downloadedRows(saved, 2);
        expect(facts.flat()).toContain(
            tr ? "Depolamalı GES" : "Storage-backed solar",
        );
        expect(facts.at(-1)![1]).toBeNull();

        const book = await workbookBlob({
            name: "MWh",
            columns: ["number", "number", "number"],
            header: tr
                ? ["Satış", "Düzeltilmiş KGÜP", "Üretim"]
                : ["Sold", "Corrected KGÜP", "Output"],
            rows: Array.from({ length: 720 }, () =>
                [2, 3, 1].map((value) => ({ kind: "number" as const, value })),
            ),
        });
        const buffer = Buffer.from(await book.arrayBuffer());
        const open = (bytes: Buffer) =>
            file.setInputFiles({
                name: "energy.xlsx",
                mimeType: book.type,
                buffer: bytes,
            });
        const parts = unzipSync(buffer);
        const name = "xl/worksheets/sheet1.xml";
        const xml = strFromU8(parts[name]!);
        const change = (text: string) =>
            open(Buffer.from(zipSync({ ...parts, [name]: strToU8(text) })));
        await change(xml.replace('r="A2"', 'r="E2"'));
        await expect(error).toContainText("745");
        await change(xml.replace('r="B2"', 'r="A2"'));
        await expect(error).toContainText(/XLSX/);
        await change(xml.replace("<v>2</v>", "<f>1+1</f><v>2</v>"));
        await expect(error).toContainText(/Formül|formulas/);
        await open(buffer);
        await expect(page.getByText(/720\/720/)).toBeVisible();
        await expect(page.locator("main output").first()).toHaveText(
            tr ? "176.400,00 TL" : "176,400.00 TL",
        );
    });
}

test("a daily import requires fresh decimal confirmation and identifies missing market data", async ({
    page,
}) => {
    await page.route("**/market-month/*/", (route) => {
        const data = market(
            new URL(route.request().url()).pathname.split("/")[2]!,
        );
        data.rows[24] = [null, null, null];
        return route.fulfill({ json: data });
    });
    await page.goto(deviationPath.en);
    await page
        .getByRole("combobox", { name: "Delivery month" })
        .selectOption("2026-10");
    await page
        .getByRole("combobox", { name: "Period" })
        .selectOption("2026-10-02");
    const input = page.locator("#energies");
    await input.fill("2026-10-02 00:00;1;1;-1");
    await expect(page.getByText(/Injection cannot be negative/)).toBeVisible();
    await input.fill("2026-10-02 00:00\t1.500\t1\t1");
    const confirm = page.getByRole("checkbox", { name: /decimal separator/ });
    await confirm.check();
    await expect(page.getByText(/Subtotal · 0\/24/)).toBeVisible();
    await page.locator("summary").filter({ hasText: "2026-10-02" }).click();
    await expect(
        page.locator("details li").filter({ hasText: "2026-10-02 00:00" }),
    ).toContainText("PTF, SMF, System direction");
    await page.locator('input[type="file"]').setInputFiles({
        name: "energy.csv",
        mimeType: "text/csv",
        buffer: Buffer.from("2026-10-02 01:00,2.000,3,1"),
    });
    await expect(confirm).not.toBeChecked();
    await expect(page.getByRole("button", { name: /Excel/ })).toHaveCount(0);
    await confirm.check();
    await expect(page.locator("main output").first()).toHaveText("148.00 TL");
});
