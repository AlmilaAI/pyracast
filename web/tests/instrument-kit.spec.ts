import type { Response } from "@playwright/test";
import { test, expect } from "./support/test";
import { readBundle } from "../src/lib/content/store";
import {
    clock,
    deliveryHours,
    deliveryMinute,
    firstOpen,
    gatesOf,
    hourSpan,
    planState,
    saleState,
    sunHours,
    timeLeft,
} from "../src/features/public-site/instruments/gates";
import {
    marketHours,
    marketSample,
} from "../src/features/public-site/instruments/market-days";
import {
    caseFragment,
    readCaseFragment,
} from "../src/features/public-site/instruments/case-fragment";
import {
    linePath,
    linearScale,
    svgPoints,
} from "../src/features/public-site/instruments/drawing";
import { whoPays } from "../src/features/public-site/instruments/who-pays";

const rules = readBundle().ruleData.rules;

test("the Istanbul clock floors the minute across midnight and the new year", () => {
    const day = "2027-01-01";
    expect(deliveryMinute(new Date("2026-12-31T20:59:59.999Z"), day)).toBe(-1);
    expect(deliveryMinute(new Date("2026-12-31T13:00:00-08:00"), day)).toBe(0);
    expect(deliveryMinute(new Date("2027-01-01T20:59:59.999Z"), day)).toBe(
        1439,
    );
    expect(deliveryMinute(new Date("2027-01-01T21:00:00Z"), day)).toBe(1440);
    expect(clock(-1)).toBe("23:59");
    expect(clock(599.99)).toBe("09:59");
    expect(clock(1440)).toBe("00:00");
    expect(hourSpan(23)).toBe("23:00–24:00");
    expect([-1, 0.25, 59.25, 61.25].map(timeLeft)).toEqual([
        "0 dk",
        "1 dk",
        "1 sa",
        "1 sa 2 dk",
    ]);
});

test("sales and plan close on their own minute for every delivery hour", () => {
    const day = "2026-12-28";
    const gates = gatesOf(rules, day)!;
    expect(gatesOf({}, day)).toBeNull();
    expect(
        gatesOf(
            {
                ...rules,
                "plan.firstNotice": [
                    { ...rules["plan.firstNotice"]![0], unit: "minutes" },
                ],
            },
            day,
        ),
    ).toBeNull();
    expect(gates).toEqual({
        offers: -690,
        results: -600,
        plan: -510,
        intradayOpen: -360,
        intradayGate: 60,
        planGate: 30,
    });
    expect(gatesOf(rules, "2026-12-31")).toEqual(gates);
    expect(gatesOf(rules, "2027-01-01")).toEqual(gates);
    expect(gatesOf(rules, "2027-01-03")).toEqual(gates);
    for (let index = 0; index < deliveryHours.length; index++) {
        const hour = deliveryHours[index]!;
        expect(hour).toBe(index);
        expect(saleState(gates, -691, hour)).toEqual({
            open: true,
            step: "offer",
            close: -690,
        });
        expect(saleState(gates, -690, hour)).toEqual({
            open: false,
            step: "wait",
            opens: -360,
        });
        expect(saleState(gates, -420, hour)).toEqual({
            open: false,
            step: "wait",
            opens: -360,
        });
        expect(saleState(gates, -360, hour).step).toBe("intraday");
        expect(saleState(gates, hour * 60 - 61, hour).open).toBe(true);
        expect(saleState(gates, hour * 60 - 60, hour)).toEqual({
            open: false,
            step: "shut",
            close: hour * 60 - 60,
        });
        expect(planState(gates, -511, hour).step).toBe("first");
        expect(planState(gates, -510, hour).step).toBe("update");
        expect(planState(gates, hour * 60 - 31, hour, true)).toEqual({
            open: false,
            step: "frozen",
            close: hour * 60 - 30,
        });
        expect(planState(gates, hour * 60 - 30, hour)).toEqual({
            open: false,
            step: "shut",
            close: hour * 60 - 30,
        });
    }
    const sunny = sunHours(day);
    expect(sunny).not.toContain(5);
    expect(sunHours("2026-06-21")).toContain(5);
    expect(firstOpen(sunny, (hour) => planState(gates, 702, hour))).toBe(13);
    expect(
        firstOpen(sunny, (hour) => planState(gates, 1439, hour)),
    ).toBeUndefined();
});

test("the market sample retains every local day and keeps its directions", () => {
    expect(marketSample.period).toEqual({
        from: "2026-11-01",
        through: "2026-12-21",
        firstHour: 8,
        lastHour: 17,
    });
    expect(marketSample.source.url).toBe("https://seffaflik.epias.com.tr/");
    const dates = Array.from({ length: 51 }, (_, i) =>
        new Date(Date.UTC(2026, 10, 1 + i)).toISOString().slice(0, 10),
    );
    expect(marketSample.dates).toEqual(dates);
    for (const date of dates) {
        expect(marketHours(date).map(({ hour }) => hour)).toEqual([
            8, 9, 10, 11, 12, 13, 14, 15, 16, 17,
        ]);
    }
    expect(marketHours("2026-11-15", 13, 13)).toEqual([
        {
            hour: 13,
            dayAheadPrice: 610.11,
            systemMarginalPrice: 1.28,
            direction: "surplus",
        },
    ]);
    expect(marketHours("2026-11-07", 8, 8)[0]?.direction).toBe("balanced");
    expect(marketHours("2026-12-10", 12, 12)[0]).toEqual({
        hour: 12,
        dayAheadPrice: 2450,
        systemMarginalPrice: 3200,
        direction: "deficit",
    });
    expect(marketHours("constructor")).toEqual([]);
    expect(marketHours("2026-11-01", 17, 8)).toEqual([]);
});

test("no page downloads the market sample before a reader asks for a day", async ({
    page,
}) => {
    const downloads = async (path: string) => {
        const scripts: Promise<string>[] = [];
        const collect = (response: Response) => {
            if (new URL(response.url()).pathname.endsWith(".js"))
                scripts.push(response.text());
        };
        page.on("response", collect);
        await page.goto(path, { waitUntil: "networkidle" });
        page.off("response", collect);
        const bodies = await Promise.all(scripts);
        expect(bodies.length, path).toBeGreaterThan(0);
        return bodies.some((body) => body.includes("610.11,1.28"));
    };
    for (const path of [
        "/tr/",
        "/tr/hesapla/kupst/",
        "/tr/rehber/kgup/",
        "/tr/rehber/enerji-dengesizligi/",
    ])
        expect(await downloads(path), path).toBe(false);
});

test("guide pages style the plant finder and the article links of a calculation", async ({
    page,
}) => {
    await page.goto("/tr/hesapla/kupst/");
    const finder = page.getByRole("combobox", { name: "Santralinizi bulun" });
    await finder.fill("GES");
    const plants = page.getByRole("listbox", { name: "Santralinizi bulun" });
    await expect(plants.getByRole("option").first()).toHaveCSS(
        "display",
        "block",
    );
    await expect(page.getByRole("button", { name: "Temizle" })).toHaveCSS(
        "border-top-style",
        "none",
    );
    await expect(
        page.getByRole("link", { name: "Listede yok mu? Hesap açın" }),
    ).toHaveCSS("text-decoration-line", "underline");
    await expect(page.locator("#nasil-hesaplanir p a").first()).toHaveCSS(
        "text-decoration-line",
        "underline",
    );
});

test("a refused copy leaves the text to take and print shows the case only on request", async ({
    page,
}) => {
    await page.addInitScript(() => {
        Object.defineProperty(navigator, "clipboard", {
            value: { writeText: () => Promise.reject(new Error("refused")) },
        });
        window.print = () => {};
    });
    await page.goto("/tr/rehber/enerji-dengesizligi/");
    await page.locator("summary", { hasText: "Paylaş" }).click();
    await page.getByRole("button", { name: "Özeti kopyala" }).click();
    const manual = page.getByRole("textbox", { name: "Kopyalanacak metin" });
    await expect(manual).toHaveValue(/TL/);
    await expect(manual).toHaveCSS("display", "block");
    await expect(page.getByRole("status").getByRole("textbox")).toHaveCount(0);

    const article = page.getByRole("heading", {
        name: /Enerji dengesizliği o saat/,
    });
    await page.emulateMedia({ media: "print" });
    await expect(article).toBeVisible();
    await page.emulateMedia({ media: "screen" });
    await page.getByRole("button", { name: "Yazdır" }).click();
    await page.emulateMedia({ media: "print" });
    await expect(article).toBeHidden();
    await page.evaluate(() => window.dispatchEvent(new Event("afterprint")));
    await expect(article).toBeVisible();
});

test("case fragments preserve localized text and keep ordinary anchors available", () => {
    const fragment = caseFragment({
        day: "2026-12-10",
        hour: 12,
        label: "Eksik +2 MWh & plan",
    });
    expect(fragment).toBe(
        "#case=day=2026-12-10&hour=12&label=Eksik+%2B2+MWh+%26+plan",
    );
    expect(Object.fromEntries(readCaseFragment(fragment)!)).toEqual({
        day: "2026-12-10",
        hour: "12",
        label: "Eksik +2 MWh & plan",
    });
    for (const hash of ["", "#hesapla", "#case=", "#case=hour=12&hour=13"]) {
        expect(readCaseFragment(hash)).toBeNull();
    }
});

test("drawing helpers project a reversed axis and close no gaps", () => {
    const y = linearScale([0, 10], [100, 0]);
    expect([y(0), y(2.5), y(10), y(12)]).toEqual([100, 75, 0, -20]);
    expect(linearScale([1, 1], [10, 20])(1)).toBe(15);
    expect(
        svgPoints([
            [0, y(0)],
            [5, y(2.5)],
            [10, y(10)],
        ]),
    ).toBe("0,100 5,75 10,0");
    expect(
        linePath([
            [0, y(0)],
            [5, y(2.5)],
        ]),
    ).toBe("M0,100 5,75");
    expect(linePath([])).toBe("");
});

test("whoPays maps every plant kind, balance group and licensed excess production", () => {
    expect(whoPays({ kind: "licensed" })).toEqual({
        lead: "Kim öder?",
        body: "Kendiniz satıyorsanız siz. Toplayıcıyla çalışıyorsanız payınızı sözleşmeniz belirler.",
        yekdem: undefined,
    });
    expect(whoPays({ kind: "licensed", abovePlan: true }).yekdem).toBe(
        "Yenilenebilir enerji desteği (YEKDEM) kapsamındaysanız planı aşan üretimin desteği bazı saatlerde kesilebilir; bu tutara dahil değil.",
    );
    expect(whoPays({ kind: "storage", abovePlan: true })).toEqual({
        lead: "Kim öder?",
        body: "Kendiniz satıyorsanız siz. Toplayıcıyla çalışıyorsanız payınızı sözleşmeniz belirler.",
        yekdem: undefined,
    });
    expect(whoPays({ kind: "licensed", inGroup: true })).toEqual({
        lead: "Kim öder?",
        body: "Tutar grup sorumlusuna yazılır, payınızı sözleşmeniz belirler.",
        yekdem: undefined,
    });
    expect(whoPays({ kind: "unlicensedDistribution" })).toEqual({
        body: "Bu tutar tek santrale çıkmaz. Satışı yapan tedarik şirketinin veya toplayıcının portföyüne hesaplanır; size kesinti olarak yansıyabilir.",
        link: {
            label: "Ek yükü kaçta çalıştırmalı? →",
            href: "/tr/hesapla/oz-tuketim/",
        },
    });
    expect(whoPays({ kind: "unlicensedTransmission" })).toEqual({
        lead: "Kim öder?",
        body: "KÜPST'yi santral sahibi öder.",
    });
});

test.describe("the home range on a phone", () => {
    test.use({
        hasTouch: true,
        viewport: { width: 390, height: 844 },
        reducedMotion: "reduce",
    });

    test("the home range follows keyboard and touch and leaves vertical scrolling available", async ({
        page,
    }) => {
        await page.goto("/tr/");
        const range = page.getByRole("slider", {
            name: "Örnek santralin yerel saati",
        });
        await expect(range).toBeVisible();
        await range.press("Home");
        await expect(range).toHaveValue("0");
        await page.evaluate(async () => {
            await document.fonts.ready;
        });
        const midnight = page.locator('time[datetime="00:00"]');
        const digitWidths = (time: typeof midnight) =>
            time
                .locator("span[aria-hidden=true]")
                .evaluateAll((digits) =>
                    digits.map((digit) => digit.getBoundingClientRect().width),
                );
        const slots = await digitWidths(midnight);
        expect(slots).toHaveLength(5);
        await range.press("ArrowRight");
        await expect(range).toHaveValue("1");
        await range.press("End");
        await expect(range).toHaveValue("1439");
        await expect(range).toHaveAttribute("aria-valuetext", /^23:59,/);
        expect(
            await digitWidths(page.locator('time[datetime="23:59"]')),
        ).toEqual(slots);
        await expect(range).toHaveCSS("touch-action", "pan-y pinch-zoom");
        const box = (await range.boundingBox())!;
        await range.tap({
            position: {
                x: Math.round(box.width / 2),
                y: Math.round(box.height / 2),
            },
        });
        await expect(range).not.toHaveValue("1439");
    });
});

test.describe("a thumb over a drawing", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("scrolling past leaves the value, a sideways move or a tap sets it", async ({
        page,
    }) => {
        await page.goto("/tr/rehber/enerji-dengesizligi/");
        await page.waitForLoadState("networkidle");
        const range = page.getByRole("slider", { name: "Üretimi sürükleyin" });
        const cdp = await page.context().newCDPSession(page);
        async function swipe(at: number, dx: number, dy: number) {
            await range.evaluate((element) =>
                element.scrollIntoView({
                    block: "center",
                    behavior: "instant",
                }),
            );
            const box = (await range.boundingBox())!;
            const x = box.x + box.width * at;
            const y = box.y + box.height / 2;
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchStart",
                touchPoints: [{ x, y }],
            });
            for (let step = 1; (dx || dy) && step <= 8; step++)
                await cdp.send("Input.dispatchTouchEvent", {
                    type: "touchMove",
                    touchPoints: [
                        { x: x + (dx * step) / 8, y: y + (dy * step) / 8 },
                    ],
                });
            // Chromium flings on lift unless the finger has rested for 80 ms, and scrollIntoView does not stop a fling.
            if (dx || dy) await page.waitForTimeout(100);
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchEnd",
                touchPoints: [],
            });
        }
        const before = await page.evaluate(() => scrollY);
        await swipe(0.8, 3, -200);
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(before);
        await expect(range).toHaveValue("8");

        // Diagonal swipe dominated by vertical motion scrolls without changing value.
        await range.evaluate((element) =>
            element.scrollIntoView({
                block: "center",
                behavior: "instant",
            }),
        );
        const beforeDiag = await page.evaluate(() => scrollY);
        await swipe(0.7, 20, -160);
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(beforeDiag);
        await expect(range).toHaveValue("8");

        // Horizontal swipe moves value cleanly.
        await swipe(0.6, -80, 2);
        await expect(range).not.toHaveValue("8");

        // Multi-touch pinch (!isPrimary) cancels drag persistently across three touch patterns.
        const main = page.locator("main");
        const box = (await range.boundingBox())!;
        const x = box.x + box.width * 0.5;
        const y = box.y + box.height / 2;

        // Pattern A: 2nd finger touches ON slider, then both fingers keep moving.
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [{ x, y, id: 1 }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchMove",
            touchPoints: [{ x: x - 30, y, id: 1 }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [
                { x: x - 30, y, id: 1 },
                { x: x + 30, y, id: 2 },
            ],
        });
        await expect(main).not.toHaveAttribute("data-dragging", "");
        const afterPinchOnSlider = await range.inputValue();
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchMove",
            touchPoints: [
                { x: x - 90, y, id: 1 },
                { x: x + 60, y, id: 2 },
            ],
        });
        await expect(main).not.toHaveAttribute("data-dragging", "");
        await expect(range).toHaveValue(afterPinchOnSlider);
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchEnd",
            touchPoints: [],
        });

        // Pattern B: 2nd finger touches OUTSIDE slider, then both fingers move.
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [{ x, y, id: 3 }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchMove",
            touchPoints: [{ x: x - 24, y, id: 3 }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [
                { x: x - 24, y, id: 3 },
                { x: 20, y: Math.max(20, box.y - 80), id: 4 },
            ],
        });
        await expect(main).not.toHaveAttribute("data-dragging", "");
        const afterPinchOutside = await range.inputValue();
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchMove",
            touchPoints: [
                { x: x - 110, y, id: 3 },
                { x: 20, y: Math.max(20, box.y - 80), id: 4 },
            ],
        });
        await expect(main).not.toHaveAttribute("data-dragging", "");
        await expect(range).toHaveValue(afterPinchOutside);
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchEnd",
            touchPoints: [],
        });

        // Pattern C: 1st finger rests OUTSIDE slider while 2nd finger drags ON slider.
        const beforeSecondOnSlider = await range.inputValue();
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [{ x: 20, y: Math.max(20, box.y - 80), id: 5 }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [
                { x: 20, y: Math.max(20, box.y - 80), id: 5 },
                { x, y, id: 6 },
            ],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchMove",
            touchPoints: [
                { x: 20, y: Math.max(20, box.y - 80), id: 5 },
                { x: x + 90, y, id: 6 },
            ],
        });
        await expect(main).not.toHaveAttribute("data-dragging", "");
        await expect(range).toHaveValue(beforeSecondOnSlider);
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchEnd",
            touchPoints: [],
        });

        await swipe(0.9, 0, 0);
        await expect
            .poll(async () => Number(await range.inputValue()))
            .toBeGreaterThan(12);
    });
});

test("dm.woff2 shapes equal tabular digits across 400/550/700, Euro glyph and fi ligature", async ({
    page,
}) => {
    await page.goto("/tr/rehber/enerji-dengesizligi/");
    await page.waitForLoadState("networkidle");
    const metrics = await page.evaluate(async () => {
        await Promise.all([
            document.fonts.load('400 100px "DM"'),
            document.fonts.load('550 100px "DM"'),
            document.fonts.load('700 100px "DM"'),
        ]);
        const host = document.createElement("div");
        host.style.cssText =
            "position:fixed;top:-9999px;left:0;visibility:hidden;white-space:nowrap;font-family:'DM';font-size:100px";
        document.body.appendChild(host);
        const measure = (
            text: string,
            weight: number,
            featureSettings: string,
        ) => {
            const span = document.createElement("span");
            span.style.fontWeight = String(weight);
            span.style.fontFeatureSettings = featureSettings;
            span.textContent = text;
            host.appendChild(span);
            const width = span.getBoundingClientRect().width;
            span.remove();
            return width;
        };
        const weights = [400, 550, 700].map((weight) => {
            const tnum = Array.from({ length: 10 }, (_, d) =>
                measure(String(d), weight, '"tnum" 1'),
            );
            const pnumOne = measure("1", weight, '"tnum" 0');
            return { weight, tnum, pnumOne };
        });
        const euro = measure("€", 400, '"tnum" 0');
        const fiLiga = measure("fi", 400, '"liga" 1');
        const fiNoLiga = measure("fi", 400, '"liga" 0');
        host.remove();
        return { weights, euro, fiLiga, fiNoLiga };
    });

    for (const row of metrics.weights) {
        const min = Math.min(...row.tnum);
        const max = Math.max(...row.tnum);
        expect(max - min, `weight ${row.weight}`).toBeLessThanOrEqual(0.2);
        expect(
            row.tnum[1]!,
            `tnum 1 > pnum 1 at ${row.weight}`,
        ).toBeGreaterThan(row.pnumOne + 5);
    }
    expect(metrics.euro).toBeGreaterThan(30);
    expect(metrics.fiLiga).toBeLessThan(metrics.fiNoLiga - 0.5);
});

test("rapid return to starting value within one delayed rAF commits the final value", async ({
    page,
}) => {
    await page.addInitScript(() => {
        const nativeRaf = window.requestAnimationFrame.bind(window);
        const queued: FrameRequestCallback[] = [];
        let hold = false;
        (
            window as unknown as {
                __holdRaf?: (v: boolean) => void;
                __flushRaf?: () => void;
            }
        ).__holdRaf = (v: boolean) => {
            hold = v;
        };
        (
            window as unknown as {
                __flushRaf?: () => void;
            }
        ).__flushRaf = () => {
            while (queued.length) {
                const cb = queued.shift()!;
                cb(performance.now());
            }
        };
        window.requestAnimationFrame = (cb) => {
            if (!hold) return nativeRaf(cb);
            queued.push(cb);
            return queued.length;
        };
    });

    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");
    const slider = page.getByRole("slider", { name: "Karşılaştırma saati" });
    await slider.scrollIntoViewIfNeeded();
    await slider.fill("7");
    await expect(slider).toHaveValue("7");

    await page.evaluate(() => {
        const input = document.querySelector(
            'input[aria-label="Karşılaştırma saati"]',
        ) as HTMLInputElement;
        const win = window as unknown as {
            __holdRaf: (v: boolean) => void;
            __flushRaf: () => void;
        };
        const valueProp = Object.getOwnPropertyDescriptor(
            HTMLInputElement.prototype,
            "value",
        )!;
        const setVal = (v: string) => valueProp.set?.call(input, v);
        win.__holdRaf(true);
        input.dispatchEvent(
            new PointerEvent("pointerdown", {
                bubbles: true,
                pointerId: 1,
                isPrimary: true,
                pointerType: "mouse",
            }),
        );
        setVal("4");
        input.dispatchEvent(new Event("input", { bubbles: true }));
        setVal("7");
        input.dispatchEvent(new Event("input", { bubbles: true }));
        window.dispatchEvent(
            new PointerEvent("pointerup", {
                bubbles: true,
                pointerId: 1,
                isPrimary: true,
                pointerType: "mouse",
            }),
        );
        win.__holdRaf(false);
        win.__flushRaf();
    });

    await expect(slider).toHaveValue("7");
});
