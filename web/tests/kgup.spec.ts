import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { readBundle } from "../src/lib/content/store";
import {
    readView,
    resolveView,
    schedule,
    stepsOf,
    verdict,
} from "../src/features/public-site/instruments/kgup/schedule";

const rules = readBundle().ruleData.rules;
const path = "/tr/rehber/kgup/";
const year = "2027-01-01";
const live = { mode: "live" } as const;

test("KGÜP changes each daily step at its own minute, including the first legal delay", () => {
    expect(schedule({}, year)).toBeUndefined();
    expect(schedule(rules, year, true)).toBeUndefined();
    for (const day of ["2026-12-31", year, "2027-01-02", "2027-01-03"]) {
        for (const delayed of day <= year ? [false] : [false, true]) {
            const events = [
                ["offers", delayed ? -585 : -690],
                ["results", delayed ? -495 : -600],
                ["planWithoutAccess", -570],
                ["plan", -510],
                ["instructions", -420],
                ["intradayOpen", -360],
                ["intradayGate", 660],
                ["updateAfter", 690],
            ] as const;
            const ordered = [...events].sort((a, b) => a[1] - b[1]);
            for (const [, minute] of events) {
                for (const at of [minute - 1, minute, minute + 1]) {
                    const reading = resolveView(rules, new Date(year), {
                        mode: "example",
                        day,
                        at,
                        hour: 12,
                        delayed,
                        frozen: false,
                    })!;
                    const { events: rows, next } = stepsOf(reading);
                    expect(rows.map(([id, time]) => [id, time])).toEqual(
                        ordered,
                    );
                    expect(next?.[0]).toBe(
                        ordered.find(([, t]) => t > at)?.[0],
                    );
                    const { trade, update } = verdict(reading, "licensed");
                    expect(trade[0]).toBe(
                        at < (delayed ? -585 : -690)
                            ? "GÖP teklifi"
                            : at < -360
                              ? "GİP açılışı"
                              : "GİP",
                    );
                    expect(update[0]).toBe(at < -510 ? "İlk bildirim" : "KGÜP");
                    expect(reading.sale.open).toBe(
                        at < (delayed ? -585 : -690) ||
                            (at >= -360 && at < 660),
                    );
                    expect(reading.plan.open).toBe(at < 690);
                }
            }
        }
    }
});

test("KGÜP covers both days minute by minute across midnight, including every hourly boundary", () => {
    for (const day of ["2026-12-31", year, "2027-01-02"]) {
        const midnight = Date.parse(day + "T00:00:00+03:00");
        const errors = [];
        for (let at = -1440; at < 1440; at++) {
            const now = new Date(midnight + at * 60000 + 59999);
            const hour = Math.min(23, Math.max(0, Math.floor((at + 61) / 60)));
            const reading = resolveView(rules, now, {
                ...live,
                selected: { day, hour, frozen: false },
            })!;
            const canUpdate = at < hour * 60 - 30;
            if (
                reading.at !== at ||
                reading.hour !== hour ||
                reading.day !== day ||
                reading.sale.open !==
                    (at < -690 || (at >= -360 && at < (hour - 1) * 60)) ||
                reading.plan.open !== canUpdate
            )
                errors.push({ day, hour, at });
        }
        expect(errors).toEqual([]);
        for (let hour = 0; hour < 24; hour++) {
            for (const offset of [-1, 0, 1]) {
                for (const gate of [60, 30]) {
                    const at = 60 * hour - gate + offset;
                    const now = new Date(midnight + at * 60000);
                    const reading = resolveView(rules, now, {
                        ...live,
                        selected: { day, hour, frozen: false },
                    })!;
                    expect(reading.sale.open).toBe(at < 60 * hour - 60);
                    expect(reading.plan.open).toBe(at < 60 * hour - 30);
                    const frozen = resolveView(rules, now, {
                        ...live,
                        selected: { day, hour, frozen: true },
                    })!;
                    expect(frozen.plan.step).toBe(
                        at < 60 * hour - 30 ? "frozen" : "shut",
                    );
                    expect(frozen.sale).toEqual(reading.sale);
                }
            }
        }
    }
});

test("KGÜP keeps the first correctable sunny hour until its last minute", () => {
    const at = (time: string) =>
        resolveView(rules, new Date("2026-12-31T" + time + "+03:00"), live)!;
    const morning = at("09:59:38");
    expect(morning.at).toBe(599);
    expect(verdict(morning, "licensed").trade[1]).toBe("1 dk kaldı");
    const noon = at("11:42:59");
    expect(noon.hour).toBe(13);
    expect(verdict(noon, "licensed").trade[1]).toBe("18 dk kaldı");
    expect(verdict(noon, "licensed").update[1]).toBe("48 dk kaldı");
    expect(at("16:29:59").day).toBe("2026-12-31");
    expect(at("16:30:00").day).toBe(year);
    expect(at("16:31:00").hour).toBe(8);
    expect(at("23:59:59").at).toBe(-1);
    expect(resolveView(rules, new Date("2026-12-31T21:00:00Z"), live)?.at).toBe(
        0,
    );
    expect(resolveView({}, new Date(year), live)).toBeUndefined();
    const view = {
        mode: "example",
        day: year,
        hour: 12,
        delayed: false,
        frozen: true,
    } as const;
    for (const at of [-421, -420, -419]) {
        const reading = resolveView(rules, new Date(year), { ...view, at })!;
        expect(reading.frozen).toBe(at >= -420);
    }
    const params = new URLSearchParams(
        "day=2027-01-01&hour=12&plant=licensed&at=0&delayed=0&frozen=1",
    );
    expect(readView(params)?.view).toEqual({ ...view, at: 0 });
    for (const [key, invalid] of Object.entries({
        day: ["2027-02-30", ""],
        hour: ["", -1, 24, 2.5],
        at: ["", 0.1, -1441, 1440],
        plant: ["", "toString"],
        frozen: ["", "2"],
        delayed: ["", "2"],
    })) {
        for (const value of invalid) {
            const bad = new URLSearchParams(params);
            bad.set(key, String(value));
            expect(readView(bad)).toBeUndefined();
        }
    }
});

const board = (page: Page) =>
    page.locator('[data-instrument="kgup-instrument"]');
const range = (page: Page) =>
    page.getByRole("slider", { name: "Türkiye saati" });
async function open(page: Page) {
    await page.clock.setFixedTime(new Date("2026-12-31T11:42:38+03:00"));
    await page.goto(path);
    await expect(range(page)).toHaveValue("702");
}

test("KGÜP live time crosses a gate and the new year without reloading", async ({
    page,
}) => {
    await page.clock.pauseAt(new Date("2026-12-31T23:59:38+03:00"));
    await page.goto(path);
    const clock = board(page).locator("time");
    await expect(clock).toHaveAttribute("datetime", "23:59");
    await expect(
        page.getByRole("button", { name: "Yarın", exact: true }),
    ).toHaveAttribute("aria-pressed", "true");
    await board(page).getByRole("combobox").nth(1).selectOption("1");
    await expect(board(page)).toContainText("1 dk kaldı");
    await page.clock.fastForward(22000);
    await expect(clock).toHaveAttribute("datetime", "00:00");
    await expect(page.getByRole("button", { name: "Bugün" })).toHaveAttribute(
        "aria-pressed",
        "true",
    );
    await expect(board(page)).toContainText("Kapandı");
    await expect(board(page)).toContainText("30 dk kaldı");
    await page.clock.fastForward(30 * 60000);
    await expect(board(page)).toContainText("iki süre de doldu");
    await page.clock.fastForward(60000);
    await expect(clock).toHaveAttribute("datetime", "00:31");
});

test("KGÜP board applies plant authority, delayed prices and a freeze only to the selected hour", async ({
    page,
    context,
}) => {
    await open(page);
    const root = board(page);
    await expect(page).toHaveTitle(
        "KGÜP nedir, saat kaça kadar bildirilir? | Pyracast",
    );
    await expect(
        root.getByRole("combobox", { name: /ilk güneşli/ }),
    ).toHaveValue("13");
    await expect(root).toContainText("18 dk kaldı");
    await expect(root).toContainText("48 dk kaldı");
    await root.getByText("Tüm saatler ve dayanakları").click();
    const rows = root.getByRole("table");
    await expect(rows.getByRole("row", { name: /GİP kapanışı/ })).toContainText(
        "18 dk kaldı",
    );
    await root.getByRole("button", { name: /10:20/ }).click();
    await expect(root).toContainText("Planı hâlâ güncelleyebilirsiniz");
    await root.getByRole("button", { name: /11:30/ }).click();
    await expect(root).toContainText("Satış ve plan açık");
    await expect(root).toContainText("13:00–14:00");
    await root.getByRole("button", { name: /16:10/ }).click();
    await expect(root).toContainText("GİP açılışı");
    await root.getByLabel(/GÖP \+/).check();
    await expect(rows.getByRole("row", { name: /GÖP teklifi/ })).toContainText(
        "14:15",
    );
    await expect(rows.getByRole("row", { name: /Kesin fiyat/ })).toContainText(
        "15:45",
    );
    await expect(rows.getByRole("row", { name: /KGÜP ve EAK/ })).toContainText(
        "15:30",
    );
    await expect(root).toContainText("Teslim · 2 Ocak 2027");
    await expect(root).toContainText("1 dk kaldı");
    await root.getByLabel(/GÖP \+/).uncheck();
    await root.getByRole("button", { name: "Şimdi" }).click();
    const freeze = root.getByLabel(/DGP talimatı/);
    await freeze.check();
    await expect(
        rows.getByRole("row", { name: /Son güncelleme/ }),
    ).toContainText("Kilitli");
    await root.getByRole("button", { name: "14:00–15:00" }).click();
    await expect(freeze).not.toBeChecked();
    const plant = root.getByLabel("Santralim");
    await plant.selectOption("distribution");
    await expect(root.getByText("Satış", { exact: true })).toBeHidden();
    await expect(root).toContainText("görevli tedarik");
    await expect(root).toContainText("Tedarik şirketinizin planı");
    await plant.selectOption("transmission");
    await expect(root).toContainText("Yetkinizle");
    await plant.selectOption("aggregator");
    await expect(root).toContainText("toplayıcınız");
    await root.getByText("Geceyi göster").click();
    await root.getByRole("button", { name: "00:00–01:00" }).click();
    await expect(root).toContainText("Önceki gün 23:30");
    await root.getByText("Geceyi gizle").click();
    await root.getByRole("button", { name: "Yarın", exact: true }).click();
    await range(page).press("Home");
    await expect(range(page)).toHaveValue("-1440");
    await range(page).press("ArrowRight");
    await expect(range(page)).toHaveValue("-1439");
    await range(page).press("End");
    await expect(range(page)).toHaveValue("1439");
    await root.getByRole("button", { name: "Bugün" }).click();
    await root.getByRole("button", { name: "14:00–15:00" }).click();
    await freeze.check();
    await context.grantPermissions(["clipboard-write", "clipboard-read"]);
    await root.getByText("Özeti kopyala").click();
    await expect
        .poll(() => page.evaluate(() => navigator.clipboard.readText()))
        .toContain("Kilitli");
    await root.getByText("Bağlantıyı kopyala").click();
    await expect
        .poll(() => page.evaluate(() => navigator.clipboard.readText()))
        .toContain("#case=");
    const link = await page.evaluate(() => navigator.clipboard.readText());
    await page.goto(link);
    await expect(root.getByLabel("Teslim saati")).toHaveValue("14");
    await expect(freeze).toBeChecked();
    await expect(plant).toHaveValue("aggregator");
    await page.evaluate(() => {
        window.print = () => {};
    });
    await root.getByRole("button", { name: "Yazdır" }).click();
    await page.emulateMedia({ media: "print" });
    await expect(
        page.getByRole("heading", { name: "KGÜP ve satış saatleri" }),
    ).toBeVisible();
});

test("KGÜP selects an hour by its row and keeps the clock", async ({
    page,
}) => {
    await open(page);
    const root = board(page);
    const time = await range(page).inputValue();
    const row = root.locator(".kgup-tracks > div[data-selected]").nth(8);
    await row.click({ position: { x: 40, y: 10 } });
    await expect(
        root.getByRole("combobox", { name: /Teslim saati/ }),
    ).toHaveValue("15");
    await expect(range(page)).toHaveValue(time);
    await expect(range(page)).toHaveAttribute("min", "-720");
    await root.getByRole("button", { name: "Yarın", exact: true }).click();
    await expect(range(page)).toHaveAttribute("min", "-1440");
});

test("KGÜP separates the two costs and checks DBP thresholds and the next day", async ({
    page,
}) => {
    await open(page);
    const root = board(page);
    const late = root.getByRole("slider", { name: "Farkı gördüğünüz an" });
    await expect(root).toContainText("1.884,00 TL");
    await late.press("ArrowLeft");
    await expect(late).toHaveAttribute("aria-valuetext", "60 dk kala");
    await expect(root).toContainText("1.884,00 TL");
    await late.press("ArrowLeft");
    await expect(root).not.toContainText("1.884,00 TL");
    await late.press("End");
    await expect(root).toContainText("2.076,00 TL");
    await root.getByLabel("Satış ve plan (MWh)").fill("");
    await expect(late).toBeHidden();
    await root.getByLabel("Satış ve plan (MWh)").fill("8");
    await expect(root).toContainText("KÜPST 0,00 TL");
    await root.getByLabel("Üretim (MWh)").fill("");
    await expect(late).toBeHidden();
    await root.getByLabel("Üretim (MWh)").fill("10");
    await expect(late).toBeVisible();
    await root.getByLabel("Arıza saati").fill("23:00");
    await expect(root).toContainText("Son saat ertesi gün 00:00");
    const mw = root.getByLabel("Güç kaybı (MW)");
    await mw.fill("30");
    await expect(root).toContainText("30 MW ve üzeri: açıklayın.");
    await root.getByLabel("Kapsam").selectOption("portfolio");
    await expect(root).toContainText(
        "50 MW altında: yalnız dâhilî bilgiyse açıklayın.",
    );
    await mw.fill("50");
    await expect(root).toContainText("50 MW ve üzeri: açıklayın.");
    await mw.fill("-5");
    await expect(root).toContainText("güç kaybını girin");
});

test.describe("KGÜP on small screens", () => {
    test.use({ hasTouch: true, reducedMotion: "reduce" });
    for (const [width, colorScheme] of [
        [320, "dark"],
        [390, "light"],
    ] as const) {
        test.describe(String(width), () => {
            test.use({ viewport: { width, height: 844 }, colorScheme });
            test("the board fits, follows touch and exposes the same gate table", async ({
                page,
            }) => {
                await open(page);
                const root = board(page);
                await expect(range(page)).toHaveCSS("touch-action", "pan-y");
                const bounds = (await range(page).boundingBox())!;
                await range(page).tap({
                    position: {
                        x: Math.round(bounds.width * 0.4),
                        y: Math.round(bounds.height / 2),
                    },
                });
                await expect(range(page)).not.toHaveValue("702");
                await root.getByLabel(/GÖP \+/).check();
                await root.getByText("Tüm saatler ve dayanakları").click();
                await expect(root.getByRole("table")).toBeVisible();
                await page.evaluate(() => window.scrollTo(0, 0));
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
                expect(await accessibilityViolations(page)).toEqual([]);
            });
        });
    }
});

test("KGÜP keeps the answer, legal references and snapshot without scripts", async ({
    browser,
    baseURL,
}) => {
    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 320, height: 844 },
    });
    try {
        const page = await context.newPage();
        await page.goto(path);
        await expect(page.locator("main header p")).toContainText("15:30");
        const root = board(page);
        await expect(root).toContainText("Sayfa açıldığında", {
            useInnerText: true,
        });
        await expect(
            root.locator("button:visible,input:visible,select:visible"),
        ).toHaveCount(0);
        await root.getByText("Tüm saatler ve dayanakları").click();
        await expect(
            root.getByRole("row", { name: /KGÜP ve EAK/ }),
        ).toContainText("15:30");
        for (const id of [
            "gop",
            "kgup",
            "eak",
            "gip",
            "kudup",
            "dgp",
            "yal",
            "yat",
            "dbp",
        ]) {
            await expect(
                page.locator("section#" + id + " p").first(),
            ).toBeVisible();
        }
    } finally {
        await context.close();
    }
});

test("KGÜP shows no bilateral countdown on a Sunday and sends an aggregated plant to its aggregator at once", async ({
    page,
}) => {
    await open(page);
    await page.evaluate(() => {
        location.hash =
            "case=day=2026-12-28&hour=12&plant=licensed&frozen=0&delayed=0&at=-600";
    });
    await expect(board(page)).toContainText("GİP açılışı");
    await expect(board(page)).not.toContainText("İkili anlaşma");
    await expect(board(page)).toContainText(
        "Toplayıcıdaysanız bu süreyi beklemeyin: arızayı derhâl toplayıcınıza bildirin",
    );
});

test("KGÜP rejects invalid shares and resumes the live clock after a past or delayed case", async ({
    page,
}) => {
    await open(page);
    const setCase = async (text: string) => {
        await page.evaluate((text) => {
            location.hash = "case=" + text;
        }, text);
    };
    const root = board(page);
    const link = "day=2027-01-01&hour=12&plant=licensed&frozen=0&delayed=0&at=";
    await setCase(link + "-421");
    await expect(root).toContainText("GİP açılışı1 sa 1 dk sonra18:00");
    await root.getByRole("button", { name: "13:00–14:00" }).click();
    await range(page).press("Home");
    await expect(root).toContainText("Teklifinizi hazırlayın");
    await setCase(link.replace("delayed=0", "delayed=1") + "-421");
    await expect(root).toContainText("doğrulanamadı");
    await root.getByRole("button", { name: "Şimdi" }).click();
    await expect(range(page)).toHaveValue("702");
    await setCase("bad=share");
    await expect(range(page)).toHaveValue("702");
    await setCase(link.replace("hour=12", "hour=25") + "-421");
    await expect(range(page)).toHaveValue("702");
    await root.getByRole("button", { name: "Yarın", exact: true }).click();
    await expect(range(page)).toHaveValue("-738");
    await page.clock.setFixedTime(new Date("2026-12-31T23:59:01+03:00"));
    await page.evaluate(() =>
        document.dispatchEvent(new Event("visibilitychange")),
    );
    await root.getByRole("button", { name: "Bugün" }).click();
    await expect(root.getByLabel("Teslim saati")).toHaveValue("17");
});
