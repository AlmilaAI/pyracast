import { accessibilityViolations } from "./support/accessibility";
import { expect, test, type Page } from "./support/test";

function readingRow(page: Page, label: string) {
    return page
        .locator("#comparison dl > div")
        .filter({ has: page.locator("dt", { hasText: label }) })
        .locator("dd");
}

test("cloudy default opens unselected with honest 10 MW label, step curves, visible handle, and Opus copy", async ({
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
            "KGÜP'ünüzle yalnızca bir önceki gün 15:30'dan önceki tahmini karşılaştırırız.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        section.getByRole("button", { name: "Bulutlu gün", exact: true }),
    ).toHaveAttribute("aria-pressed", "true");

    await expect(section.locator("dl")).toHaveCount(0);
    await expect(
        section.getByText("Saatleri görmek için sürükleyin", { exact: true }),
    ).toBeVisible();
    await expect(section.getByText("10:00", { exact: true })).toBeVisible();
    await expect(section.getByText("13:00", { exact: true })).toBeVisible();
    await expect(
        section.getByText(
            "10:00'daki düşüş tahminde var. 13:00'te bulut beklenenden yoğun; üretim tahminin 4,8 MWh altında.",
            { exact: true },
        ),
    ).toBeVisible();

    const text = await section.innerText();
    expect(text).not.toContain("%");
    expect(text).not.toContain("öngördük");
    expect(text.toUpperCase()).not.toContain("SNOW1");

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
    for (const path of stepPaths) {
        expect(path.d).toContain("H");
    }
    expect(stepPaths[0]!.dash).not.toBe("none");
    expect(stepPaths[1]!.dash).toBe("none");
    expect(stepPaths[2]!.dash).toBe("none");
    expect(stepPaths[1]!.width).toBeGreaterThan(stepPaths[2]!.width);

    const slider = section.getByRole("slider", { name: "Karşılaştırma saati" });
    await expect(slider).toHaveCSS("opacity", "1");
    await expect(slider).toHaveAttribute(
        "aria-valuetext",
        "Saatleri görmek için sürükleyin",
    );
    const sliderRect = (await slider.boundingBox())!;
    expect(sliderRect.height).toBeGreaterThanOrEqual(44);

    await slider.focus();
    await slider.press("ArrowRight");
    await expect(slider).toHaveValue("7");
    await expect(readingRow(page, "Tahmin")).toHaveText("6,9 MWh");
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("2,1 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("7,4 MWh");

    await slider.press("ArrowLeft");
    await slider.press("ArrowLeft");
    await slider.press("ArrowLeft");
    await expect(slider).toHaveValue("4");
    await expect(readingRow(page, "Tahmin")).toHaveText("2,4 MWh");
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("2,2 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("3,4 MWh");

    await section
        .getByRole("button", { name: "Açık gün", exact: true })
        .click();
    await expect(
        section.getByText("Tahmin ile üretim gün boyu birbirine yakın.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(readingRow(page, "Tahmin")).toHaveText("6,3 MWh");
});

test("outage tab proves 14:10 entry market rules (15:00 KGÜP, 16:00 intraday) and separates before/after forecasts", async ({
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
    await expect(
        section.getByText("Girişten sonraki tahmin", { exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText("Arıza 13:00", { exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText("Giriş 14:10", { exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText("15:00 KGÜP", { exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText("16:00 gün içi", { exact: true }),
    ).toBeVisible();
    await expect(section).toContainText(
        "Arıza 13:00'te başladı, 14:10'da girildi. KGÜP 15:00 saatinden, gün içi satış 16:00 saatinden itibaren düzeltilebilir.",
    );
    await expect(section).toContainText("TEİAŞ talimatı veya kısıtı yoksa.");

    const slider = section.getByRole("slider", { name: "Karşılaştırma saati" });
    await slider.focus();
    await slider.press("ArrowRight");
    await expect(slider).toHaveValue("7");
    await expect(section.locator("dl dt").first()).toHaveText(
        "Girişten önceki tahmin",
    );
    await expect(readingRow(page, "Girişten önceki tahmin")).toHaveText(
        "8,0 MWh",
    );
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("0,0 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("7,6 MWh");
    await expect(
        section.locator("dl dt", { hasText: "Girişten sonraki tahmin" }),
    ).toHaveCount(0);

    await slider.press("ArrowRight");
    await slider.press("ArrowRight");
    await expect(slider).toHaveValue("9");
    await expect(readingRow(page, "Girişten önceki tahmin")).toHaveText(
        "5,2 MWh",
    );
    await expect(readingRow(page, "Girişten sonraki tahmin")).toHaveText(
        "0,0 MWh",
    );
    await expect(readingRow(page, "Gerçek üretim")).toHaveText("0,0 MWh");
    await expect(readingRow(page, "İlk KGÜP")).toHaveText("5,0 MWh");
});

test("English comparison renders exact Opus copy, methodology link, pointer drag, and settle-wash rules", async ({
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
            "We compare your schedule only with a forecast made before 15:30 the day before.",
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
        section.getByText("Drag to see each hour", { exact: true }),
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
    await slider.focus();
    await slider.press("Home");
    await expect(slider).toHaveValue("0");
    await expect(slider).toHaveAttribute(
        "aria-valuetext",
        "06:00–07:00, Forecast 0.0 MWh, Actual output 0.0 MWh, First schedule 0.0 MWh",
    );
    await expect
        .poll(() =>
            page.evaluate(
                () =>
                    (window as unknown as { __washCount: number }).__washCount,
            ),
        )
        .toBe(1);

    const box = (await slider.boundingBox())!;
    await page.mouse.move(box.x + box.width * 0.72, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.up();
    await expect(section.locator("dl")).toHaveCount(1);

    await page.emulateMedia({ reducedMotion: "reduce" });
    const countBefore = await page.evaluate(
        () => (window as unknown as { __washCount: number }).__washCount,
    );
    await section.getByRole("button", { name: "Outage", exact: true }).click();
    await expect(section).toContainText(
        "The outage began at 13:00 and was entered at 14:10. The schedule can be corrected from the 15:00 hour, intraday sales from the 16:00 hour.",
    );
    await expect(section).toContainText(
        "Unless TEİAŞ has issued an instruction or restriction.",
    );
    await slider.focus();
    await slider.press("End");
    expect(
        await page.evaluate(
            () => (window as unknown as { __washCount: number }).__washCount,
        ),
    ).toBe(countBefore);
});

test.describe("touch", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
    test("touching the visible handle on mobile selects an hour cleanly", async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto("/tr/");
        const section = page.locator("#comparison");
        const slider = section.getByRole("slider", {
            name: "Karşılaştırma saati",
        });
        await slider.scrollIntoViewIfNeeded();
        await slider.tap({ position: { x: 16, y: 22 } });
        await expect(slider).toHaveAttribute("aria-valuetext", /^06:00–07:00,/);
    });
});

for (const viewport of [
    { width: 360, height: 844 },
    { width: 390, height: 844 },
    { width: 1440, height: 900 },
])
    for (const [path, outageTab] of [
        ["/tr/", "Arızalı gün"],
        ["/", "Outage"],
    ] as const)
        test(`comparison passes axe, 44px targets, 12px minimum text, and zero overflow on ${path} at ${viewport.width}x${viewport.height}`, async ({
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

            await section
                .getByRole("button", { name: outageTab, exact: true })
                .click();
            expect(await accessibilityViolations(page, "#comparison")).toEqual(
                [],
            );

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
