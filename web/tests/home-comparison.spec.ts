import { accessibilityViolations } from "./support/accessibility";
import { expect, test, type Page } from "./support/test";

function readingRow(page: Page, label: string) {
    return page
        .locator("#comparison dl > div")
        .filter({ has: page.locator("dt", { hasText: label }) })
        .locator("dd");
}

function parseStepHeights(d: string): number[] {
    const matches = [...d.matchAll(/[ML](\d+),(\d+(?:\.\d+)?)H(\d+)/g)];
    return matches.map((m) => Math.round(100 - Number(m[2])));
}

async function assertMarkersClearCurvesAndCard(page: Page) {
    const overlaps = await page.evaluate(() => {
        const card = document.querySelector("#comparison > div")!;
        const plot = document.querySelector("#comparison figure > div")!;
        const cardRect = card.getBoundingClientRect();
        const plotRect = plot.getBoundingClientRect();
        const markers = [...plot.querySelectorAll("i")];
        const paths = [...plot.querySelectorAll("svg path:nth-child(n+2)")];

        const hourOf = (label: string): number => {
            if (label.includes("10:00")) return 5;
            if (label.includes("13:00")) return 8;
            if (label.includes("14:10")) return 9;
            if (label.includes("15:00")) return 10;
            if (label.includes("16:00")) return 11;
            throw new Error(`Unexpected marker: ${label}`);
        };

        const issues: string[] = [];
        const rects = markers.map((el) => ({
            text: el.textContent?.trim() ?? "",
            rect: el.getBoundingClientRect(),
        }));

        for (let i = 0; i < rects.length; i += 1) {
            const { text, rect } = rects[i]!;
            if (
                rect.left < cardRect.left - 0.5 ||
                rect.right > cardRect.right + 0.5
            ) {
                issues.push(`${text} overflows card`);
            }
            for (let j = i + 1; j < rects.length; j += 1) {
                const other = rects[j]!;
                const xOverlap =
                    rect.left < other.rect.right &&
                    rect.right > other.rect.left;
                const yOverlap =
                    rect.top < other.rect.bottom &&
                    rect.bottom > other.rect.top;
                if (xOverlap && yOverlap) {
                    issues.push(`${text} overlaps marker ${other.text}`);
                }
            }

            const bucket = hourOf(text);
            const targetX = bucket * 10;
            for (const path of paths) {
                const d = path.getAttribute("d") ?? "";
                for (const m of d.matchAll(
                    /[ML](\d+),(\d+(?:\.\d+)?)H(\d+)/g,
                )) {
                    if (Number(m[1]) !== targetX) continue;
                    const curveY =
                        plotRect.top + (Number(m[2]) / 100) * plotRect.height;
                    if (rect.bottom > curveY - 1.6 && rect.top < curveY + 1.6) {
                        issues.push(
                            `${text} overlaps curve at y=${m[2]} in bucket ${bucket}`,
                        );
                    }
                }
            }
        }
        return issues;
    });
    expect(overlaps).toEqual([]);
}

test("cloudy default opens at 13:00 with 10 MW label, 15-hour step curves, MWh axis, and visible focused handle", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");

    const section = page.locator("#comparison");
    await expect(
        section.getByText("Temsili veri · 10 MW", { exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText(
            "KGÜP’ünüzle karşılaştırırken yalnızca bir önceki gün 15:30’dan önce yayımlanmış hava tahminini kullanırız.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        section.getByRole("button", { name: "Bulutlu gün", exact: true }),
    ).toHaveAttribute("aria-pressed", "true");

    await expect(section.locator("section > div > strong")).toHaveText(
        "13:00–14:00",
    );
    await expect(readingRow(page, "Tahmin")).toHaveText("6,9 MWh");
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("2,1 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("7,4 MWh");
    await expect(section.locator("figure u")).toHaveCount(1);
    await expect(
        section.locator("figure > p", {
            hasText: "Saatleri görmek için sürükleyin",
        }),
    ).toBeVisible();
    await expect(section.locator("em b")).toHaveText("MWh");
    await expect(section.getByText("10:00", { exact: true })).toBeVisible();
    await expect(section.getByText("13:00", { exact: true })).toBeVisible();
    await expect(
        section.getByText(
            "10:00’daki düşüş tahminde var. 13:00’te bulut beklenenden yoğun; üretim tahminin 4,8 MWh altında.",
            { exact: true },
        ),
    ).toBeVisible();

    const text = await section.innerText();
    expect(text).not.toContain("%");
    expect(text).not.toContain("öngördük");
    expect(text.toUpperCase()).not.toContain("SNOW1");

    const svg = section.locator("svg");
    await expect(svg).toHaveAttribute("viewBox", "0 0 150 100");
    await expect(section.locator("svg polyline")).toHaveCount(0);

    const stepPaths = await section
        .locator("svg path:nth-child(n+2)")
        .evaluateAll((paths) =>
            paths.map((p) => ({
                d: p.getAttribute("d") ?? "",
                dash: getComputedStyle(p).strokeDasharray,
                width: parseFloat(getComputedStyle(p).strokeWidth),
            })),
        );
    expect(stepPaths).toHaveLength(3);
    expect(stepPaths[0]!.dash).not.toBe("none");
    expect(stepPaths[1]!.dash).toBe("none");
    expect(stepPaths[2]!.dash).toBe("none");
    expect(stepPaths[1]!.width).toBeGreaterThan(stepPaths[2]!.width);

    const cloudySched = parseStepHeights(stepPaths[0]!.d);
    const cloudyAct = parseStepHeights(stepPaths[1]!.d);
    const cloudyFc = parseStepHeights(stepPaths[2]!.d);
    expect(cloudyFc).toHaveLength(15);
    expect(cloudyFc[0]).toBe(0);
    expect(cloudyFc[5]).toBe(24);
    expect(cloudyAct[5]).toBe(22);
    expect(cloudySched[5]).toBe(34);
    expect(cloudyFc[8]).toBe(69);
    expect(cloudyAct[8]).toBe(21);
    expect(cloudySched[8]).toBe(74);
    expect(cloudyFc[14]).toBe(0);
    const sumAbs = (a: number[], b: number[]) =>
        a.reduce((acc, v, i) => acc + Math.abs(v - b[i]!), 0);
    expect(sumAbs(cloudyAct, cloudyFc)).toBe(90);
    expect(sumAbs(cloudyAct, cloudySched)).toBe(122);

    await assertMarkersClearCurvesAndCard(page);

    const panel = section.locator("section > div");
    const initialPanelHeight = (await panel.boundingBox())!.height;

    const slider = section.getByRole("slider", { name: "Karşılaştırma saati" });
    await expect(slider).toHaveCSS("opacity", "1");
    await expect(slider).toHaveValue("8");
    await expect(slider).toHaveAttribute(
        "aria-valuetext",
        "13:00–14:00, Tahmin 6,9 MWh, Gerçek üretim 2,1 MWh, İlk KGÜP 7,4 MWh",
    );
    const sliderRect = (await slider.boundingBox())!;
    expect(sliderRect.height).toBeGreaterThanOrEqual(44);

    // Keyboard focus must preserve native slider appearance (not appearance: none)
    // and selected hour band must paint behind SVG curves.
    await slider.focus();
    await slider.press("ArrowLeft");
    await expect(slider).toHaveValue("7");
    await slider.press("ArrowRight");
    await expect(slider).toHaveValue("8");
    const focusCheck = await slider.evaluate((el) => ({
        focusVisible: el.matches(":focus-visible"),
        appearance: getComputedStyle(el).appearance,
        opacity: getComputedStyle(el).opacity,
    }));
    expect(focusCheck.focusVisible).toBe(true);
    expect(focusCheck.appearance).not.toBe("none");
    expect(focusCheck.opacity).toBe("1");

    const stacking = await section.evaluate((root) => {
        const svgEl = root.querySelector("svg")!;
        const bandEl = root.querySelector("figure u")!;
        const svgStyle = getComputedStyle(svgEl);
        const bandStyle = getComputedStyle(bandEl);
        return {
            svgPos: svgStyle.position,
            svgZ: Number(svgStyle.zIndex),
            bandZ: bandStyle.zIndex,
        };
    });
    expect(stacking.svgPos).toBe("relative");
    expect(stacking.svgZ).toBeGreaterThanOrEqual(1);
    expect(stacking.bandZ).toBe("auto");

    await expect(readingRow(page, "Tahmin")).toHaveText("6,9 MWh");
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("2,1 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("7,4 MWh");
    expect(
        Math.abs((await panel.boundingBox())!.height - initialPanelHeight),
    ).toBeLessThanOrEqual(2);

    await slider.press("Home");
    await expect(slider).toHaveValue("0");
    await expect(section.locator("section > div > strong")).toHaveText(
        "05:00–06:00",
    );
    await expect(readingRow(page, "Tahmin")).toHaveText("0,0 MWh");

    await slider.press("End");
    await expect(slider).toHaveValue("14");
    await expect(section.locator("section > div > strong")).toHaveText(
        "19:00–20:00",
    );

    await section
        .getByRole("button", { name: "Açık gün", exact: true })
        .click();
    await expect(
        section.getByText("Tahmin ile üretim gün boyu birbirine yakın.", {
            exact: true,
        }),
    ).toBeVisible();
    const clearPaths = await section
        .locator("svg path:nth-child(n+2)")
        .evaluateAll((paths) => paths.map((p) => p.getAttribute("d") ?? ""));
    const clearSched = parseStepHeights(clearPaths[0]!);
    const clearAct = parseStepHeights(clearPaths[1]!);
    const clearFc = parseStepHeights(clearPaths[2]!);
    expect(sumAbs(clearAct, clearFc)).toBe(22);
    expect(sumAbs(clearAct, clearSched)).toBe(35);
});

test("outage tab proves 14:10 entry market rules and draws non-overlapping before/after forecast curves", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");

    const section = page.locator("#comparison");
    await section
        .getByRole("button", { name: "Arızalı gün", exact: true })
        .click();

    await expect(
        section.getByText("Girişten önceki tahmin", { exact: true }),
    ).toBeVisible();
    for (const marker of [
        "Arıza 13:00",
        "Giriş 14:10",
        "KGÜP 15:00",
        "Gün içi 16:00",
    ]) {
        await expect(section.getByText(marker, { exact: true })).toBeVisible();
    }
    await expect(
        section.getByText(
            "Arıza 13:00’te başladı, 14:10’da girildi. Gün içi satış 16:00 saatinden, TEİAŞ talimatı veya kısıtı yoksa KGÜP 15:00 saatinden itibaren düzeltilebilir.",
            { exact: true },
        ),
    ).toBeVisible();

    // Verify non-overlapping outage forecast curves:
    // path[2] = before entry (dashed, full 05:00–20:00: M0..H150)
    // path[3] = after entry (solid, strictly 15:00–20:00 at zero: M100,100..H150)
    const outagePaths = await section
        .locator("svg path:nth-child(n+2)")
        .evaluateAll((paths) =>
            paths.map((p) => ({
                d: p.getAttribute("d") ?? "",
                dash: getComputedStyle(p).strokeDasharray,
            })),
        );
    expect(outagePaths).toHaveLength(4);
    expect(outagePaths[2]!.dash).not.toBe("none");
    expect(outagePaths[2]!.d).toMatch(/^M0,100H10.*H150$/);
    expect(outagePaths[3]!.dash).toBe("none");
    expect(outagePaths[3]!.d).toBe(
        "M100,100H110L110,100H120L120,100H130L130,100H140L140,100H150",
    );

    await assertMarkersClearCurvesAndCard(page);

    const slider = section.getByRole("slider", { name: "Karşılaştırma saati" });
    await expect(slider).toHaveValue("8");
    await expect(section.locator("section > div > strong")).toHaveText(
        "13:00–14:00",
    );
    await expect(readingRow(page, "Girişten önceki tahmin")).toHaveText(
        "8,0 MWh",
    );
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("0,0 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("7,6 MWh");
    await expect(
        section.locator("dl dt", { hasText: "Girişten sonraki tahmin" }),
    ).toHaveCount(0);

    await slider.focus();
    await slider.press("ArrowRight");
    await expect(slider).toHaveValue("9");
    await expect(section.locator("section > div > strong")).toHaveText(
        "14:00–15:00",
    );
    await expect(readingRow(page, "Girişten önceki tahmin")).toHaveText(
        "7,0 MWh",
    );
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("0,0 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("6,7 MWh");
    await expect(
        section.locator("dl dt", { hasText: "Girişten sonraki tahmin" }),
    ).toHaveCount(0);

    await slider.press("ArrowRight");
    await expect(slider).toHaveValue("10");
    await expect(section.locator("section > div > strong")).toHaveText(
        "15:00–16:00",
    );
    await expect(readingRow(page, "Girişten önceki tahmin")).toHaveText(
        "5,2 MWh",
    );
    await expect(readingRow(page, "Girişten sonraki tahmin")).toHaveText(
        "0,0 MWh",
    );
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("0,0 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("5,0 MWh");
});

test("English comparison renders cutoff rule, methodology link, genuine pointer drag, and settle-wash", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.goto("/");

    const section = page.locator("#comparison");
    await expect(
        section.getByText("Illustrative data · 10 MW", { exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText(
            "When we compare with your schedule, we use only weather forecasts published before 15:30 the day before.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        section.getByRole("link", {
            name: "How we measure forecasts",
            exact: true,
        }),
    ).toHaveAttribute("href", "/how-we-measure-forecasts/");
    await expect(
        section.locator("figure > p", { hasText: "Drag to see each hour" }),
    ).toBeVisible();
    await expect(
        section.getByText(
            "The 10:00 dip is in the forecast. At 13:00 cloud is heavier than expected, and output is 4.8 MWh below forecast.",
            { exact: true },
        ),
    ).toBeVisible();

    const enText = (await section.innerText()).toLowerCase();
    expect(enText).not.toContain("without hindsight");
    expect(enText).not.toContain("predicted");
    expect(enText).not.toContain("anticipated");

    await section.evaluate((root) => {
        (window as unknown as { __washCount?: number }).__washCount = 0;
        root.addEventListener("animationstart", (event) => {
            if (
                event.target instanceof HTMLElement &&
                event.target.classList.contains("solar-settle-wash")
            ) {
                (window as unknown as { __washCount: number }).__washCount += 1;
            }
        });
    });

    const slider = section.getByRole("slider", { name: "Comparison hour" });
    await slider.scrollIntoViewIfNeeded();
    const box = (await slider.boundingBox())!;
    const hourX = (index: number) => 8 + ((box.width - 16) * index) / 14;
    const midY = box.y + box.height / 2;

    // Genuine multi-step pointer drag from 13:00 (index 8) to 10:00 (index 5)
    await page.mouse.move(box.x + hourX(8), midY);
    await page.mouse.down();
    await expect(readingRow(page, "Forecast")).toHaveText("6.9 MWh");
    await page.mouse.move(box.x + hourX(5), midY, { steps: 6 });
    await expect(readingRow(page, "Forecast")).toHaveText("2.4 MWh");
    await page.mouse.up();
    await expect(slider).toHaveAttribute(
        "aria-valuetext",
        "10:00–11:00, Forecast 2.4 MWh, Actual output 2.2 MWh, First schedule 3.4 MWh",
    );
    await expect
        .poll(() =>
            page.evaluate(
                () =>
                    (window as unknown as { __washCount: number }).__washCount,
            ),
        )
        .toBe(1);

    // Wait for the settle-wash animation to complete before enabling reduced motion
    await expect(section.locator(".solar-settle-wash")).toHaveCount(0);

    await page.emulateMedia({ reducedMotion: "reduce" });
    const countBefore = await page.evaluate(
        () => (window as unknown as { __washCount: number }).__washCount,
    );
    await section.getByRole("button", { name: "Outage", exact: true }).click();
    await expect(
        section.getByText(
            "The outage began at 13:00 and was entered at 14:10. Intraday sales can be corrected from the 16:00 hour and, unless TEİAŞ has issued an instruction or restriction, the schedule from the 15:00 hour.",
            { exact: true },
        ),
    ).toBeVisible();
    await assertMarkersClearCurvesAndCard(page);

    await slider.focus();
    await slider.press("End");
    await expect(slider).toHaveValue("14");
    expect(
        await page.evaluate(
            () => (window as unknown as { __washCount: number }).__washCount,
        ),
    ).toBe(countBefore);
});

test("scripting disabled hides interactive tabs, slider, and drag hint while keeping chart and 13:00 hourly readings visible", async ({
    browser,
}) => {
    const context = await browser.newContext({
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    const page = await context.newPage();
    try {
        await page.goto("/tr/");
        const section = page.locator("#comparison");
        await expect(
            section.getByText("Temsili veri · 10 MW", { exact: true }),
        ).toBeVisible();
        await expect(section.locator("[role='group']")).toBeHidden();
        await expect(section.locator("input[type='range']")).toBeHidden();
        await expect(
            section.getByText("Saatleri görmek için sürükleyin", {
                exact: true,
            }),
        ).toBeHidden();
        await expect(section.locator("figure u")).toBeVisible();
        await expect(section.locator("section > div > strong")).toHaveText(
            "13:00–14:00",
        );
        await expect(readingRow(page, "Tahmin")).toHaveText("6,9 MWh");
        await expect(readingRow(page, "Gerçek üretim")).toHaveText("2,1 MWh");
        await expect(readingRow(page, "İlk KGÜP")).toHaveText("7,4 MWh");
    } finally {
        await context.close();
    }
});

test.describe("touch", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
    test("touch dragging the visible handle across hours updates the reading cleanly", async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto("/tr/");
        const section = page.locator("#comparison");
        const slider = section.getByRole("slider", {
            name: "Karşılaştırma saati",
        });
        await slider.scrollIntoViewIfNeeded();
        const box = (await slider.boundingBox())!;
        const hourX = (index: number) =>
            Math.round(box.x + 8 + ((box.width - 16) * index) / 14);
        const y = Math.round(box.y + box.height / 2);

        const cdp = await page.context().newCDPSession(page);
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [{ x: hourX(3), y, id: 1 }],
        });
        for (const idx of [4, 5, 7, 8]) {
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchMove",
                touchPoints: [{ x: hourX(idx), y, id: 1 }],
            });
        }
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchEnd",
            touchPoints: [],
        });

        await expect(slider).toHaveValue("8");
        await expect(section.locator("section > div > strong")).toHaveText(
            "13:00–14:00",
        );
        await expect(readingRow(page, "Tahmin")).toHaveText("6,9 MWh");
        await expect(readingRow(page, "Gerçek üretim")).toHaveText("2,1 MWh");
    });
});

for (const viewport of [
    { width: 320, height: 844 },
    { width: 360, height: 844 },
    { width: 390, height: 844 },
    { width: 1440, height: 900 },
])
    for (const [path, outageTab] of [
        ["/tr/", "Arızalı gün"],
        ["/", "Outage"],
    ] as const)
        test(`comparison passes axe, marker separation, single-row buttons, 44px targets, 12px text, and zero overflow on ${path} at ${viewport.width}x${viewport.height}`, async ({
            page,
        }) => {
            await page.setViewportSize(viewport);
            await page.emulateMedia({ reducedMotion: "reduce" });
            await page.goto(path);
            await page.evaluate(() => document.fonts.ready);

            const section = page.locator("#comparison");
            await section.scrollIntoViewIfNeeded();
            expect(await accessibilityViolations(page, "#comparison")).toEqual(
                [],
            );
            await assertMarkersClearCurvesAndCard(page);

            const dayButtons = section.locator("[role='group'] button");
            expect(await dayButtons.count()).toBe(3);
            const buttonTops = await Promise.all(
                [0, 1, 2].map(
                    async (i) => (await dayButtons.nth(i).boundingBox())!.y,
                ),
            );
            expect(Math.abs(buttonTops[0]! - buttonTops[1]!)).toBeLessThan(2);
            expect(Math.abs(buttonTops[1]! - buttonTops[2]!)).toBeLessThan(2);

            await section
                .getByRole("button", { name: outageTab, exact: true })
                .click();
            expect(await accessibilityViolations(page, "#comparison")).toEqual(
                [],
            );
            await assertMarkersClearCurvesAndCard(page);

            const slider = section.getByRole("slider");
            await slider.focus();
            await slider.press("ArrowRight");
            await slider.press("ArrowRight");
            await slider.press("ArrowRight");
            expect(await accessibilityViolations(page, "#comparison")).toEqual(
                [],
            );

            const sliderBox = (await slider.boundingBox())!;
            expect(sliderBox.height).toBeGreaterThanOrEqual(44);
            expect(sliderBox.width).toBeGreaterThanOrEqual(44);

            const controls = section.locator("button, a");
            const controlCount = await controls.count();
            expect(controlCount).toBeGreaterThanOrEqual(3);
            for (let i = 0; i < controlCount; i += 1) {
                const rect = (await controls.nth(i).boundingBox())!;
                expect(rect.height).toBeGreaterThanOrEqual(44);
                expect(rect.width).toBeGreaterThanOrEqual(44);
            }

            const smallText = await section
                .locator("*")
                .evaluateAll((elements) =>
                    elements
                        .filter(
                            (element) =>
                                [...element.childNodes].some(
                                    (node) =>
                                        node.nodeType === Node.TEXT_NODE &&
                                        node.textContent!.trim(),
                                ) &&
                                parseFloat(getComputedStyle(element).fontSize) <
                                    12,
                        )
                        .map((element) => element.textContent),
                );
            expect(smallText).toEqual([]);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(viewport.width);
        });
