import { test, expect } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { pricedDay } from "../src/features/public-site/hour-cost";
import { readBundle } from "../src/lib/content/store";

test("December prices and a winter plan reproduce the two hourly settlements", () => {
    const { rules } = readBundle().ruleData;
    const day = pricedDay(rules)!;
    expect(day.date).toBe("10 Aralık 2026");
    expect(day.columns.map((row) => row.soldMwh)).toEqual([
        2.49, 4.05, 5.09, 5.54, 5.36, 4.57, 3.21, 1.41,
    ]);
    const at = (hour: number) =>
        day.columns.find((row) => row.hour === hour)!.costs;
    // 3200 × 1.06 − 2967, plus (1 − 5.36 × .08) × 3200 × .05.
    expect(at(13).short).toEqual({ change: -1, loss: 425, charge: 91.392 });
    // 4497.20 × 1.06 − 3490.33, plus (1 − 1.41 × .08) × 4497.20 × .05.
    expect(at(16).short).toEqual({
        change: -1,
        loss: 1276.702,
        charge: 199.495792,
    });
    expect(at(13).extra).toEqual({ change: 1, loss: 89.01, charge: 91.392 });
    expect(at(16).extra).toEqual({
        change: 1,
        loss: 104.7099,
        charge: 199.495792,
    });
    // The first hour of the fault is past its KGÜP gate.
    for (const {
        hour,
        costs: { fault, revised },
    } of day.columns) {
        expect(revised).toEqual(hour === 11 ? fault : { ...fault, charge: 0 });
    }
    expect(at(12).fault.charge).toBeGreaterThan(0);
    expect(at(14).fault.charge).toBe(0);
    expect(pricedDay({})).toBeNull();
    const withoutImbalance = { ...rules };
    delete withoutImbalance["imbalance.k.deficit"];
    expect(pricedDay(withoutImbalance)).toBeNull();
});

test("the keyboard compares one hour at a time after the rules change", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2027-01-02T09:00Z"));
    await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "light" });
    await page.goto("/tr/");
    const section = page.getByRole("region", { name: /Aynı 1 MWh/ });
    const sentence = section.locator("[aria-live]");
    await expect(sentence).toHaveText(
        "10 Aralık 2026’da 1 MWh eksik üretim saat 13’te 516 TL, saat 16’da 1.476 TL tuttu.",
    );
    const more = section.getByRole("button", { name: "1 MWh fazla" });
    await more.press("Space");
    await expect(more).toHaveAttribute("aria-pressed", "true");
    await expect(sentence).toContainText(
        "fazla üretim saat 13’te 180 TL, saat 16’da 304 TL",
    );
    await page.keyboard.press("Tab");
    await page.keyboard.press("Enter");
    await expect(sentence).toContainText("Dengesizlik 2.427 TL, KÜPST 513 TL");
    await section.getByRole("button", { name: "1 MWh eksik" }).press("Enter");
    await expect(sentence).toContainText("eksik üretim");
    await expect(section.getByRole("link")).toHaveAttribute(
        "href",
        "/tr/hesapla/kupst/",
    );
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("re-clicking İstasyon arızası keeps the revised plan and highlights only KÜPST with reduced-motion support", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2027-01-02T09:00Z"));
    await page.emulateMedia({
        reducedMotion: "no-preference",
        colorScheme: "light",
    });
    await page.goto("/tr/");
    const section = page.getByRole("region", { name: /Aynı 1 MWh/ });
    const sentence = section.locator("[aria-live]");
    const faultBtn = section.getByRole("button", { name: "İstasyon arızası" });
    const reviseBtn = section.getByRole("button", { name: "KGÜP’ü düşür" });
    const keepBtn = section.getByRole("button", { name: "Aynı bırak" });

    type WashStart = {
        name: string;
        duration: string;
        hasDataDir: boolean;
        insideImbalance: boolean;
    };
    await section.evaluate((root) => {
        const events: WashStart[] = [];
        (
            window as unknown as { __kupstWashStarts?: WashStart[] }
        ).__kupstWashStarts = events;
        root.addEventListener("animationstart", (event) => {
            const target = event.target;
            if (
                !(target instanceof HTMLElement) ||
                !target.classList.contains("solar-settle-wash")
            ) {
                return;
            }
            const s = getComputedStyle(target);
            const firstStrong = root.querySelector("[aria-live] strong");
            events.push({
                name: s.animationName,
                duration: s.animationDuration,
                hasDataDir: target.hasAttribute("data-dir"),
                insideImbalance: !!firstStrong?.contains(target),
            });
        });
    });
    const washStarts = () =>
        page.evaluate(
            () =>
                (window as unknown as { __kupstWashStarts?: WashStart[] })
                    .__kupstWashStarts ?? [],
        );

    // Entering İstasyon arızası shows fault totals without triggering the KÜPST wash.
    await faultBtn.click();
    await expect(sentence).toContainText("Dengesizlik 2.794 TL, KÜPST 455 TL");
    await expect(section.locator(".solar-settle-wash")).toHaveCount(0);
    expect(await washStarts()).toHaveLength(0);

    // Lowering KGÜP changes only KÜPST and triggers a directionless 400ms opacity wash behind KÜPST only.
    await reviseBtn.click();
    await expect(reviseBtn).toHaveAttribute("aria-pressed", "true");
    await expect(keepBtn).toHaveAttribute("aria-pressed", "false");
    await expect(sentence).toContainText("Dengesizlik 2.794 TL, KÜPST 157 TL");
    await expect.poll(async () => (await washStarts()).length).toBe(1);
    expect((await washStarts())[0]).toEqual({
        name: "solarSettleWash",
        duration: "0.4s",
        hasDataDir: false,
        insideImbalance: false,
    });
    // Completed wash unmounts cleanly once its 400ms animation ends.
    await expect(section.locator(".solar-settle-wash")).toHaveCount(0);

    // Re-clicking already-active İstasyon arızası must NOT reset KGÜP’ü düşür or re-trigger the wash.
    await faultBtn.click();
    await expect(faultBtn).toHaveAttribute("aria-pressed", "true");
    await expect(reviseBtn).toHaveAttribute("aria-pressed", "true");
    await expect(keepBtn).toHaveAttribute("aria-pressed", "false");
    await expect(sentence).toContainText("Dengesizlik 2.794 TL, KÜPST 157 TL");
    expect(await washStarts()).toHaveLength(1);

    // Dragging an unrelated slider (DayAxis) toggles main[data-dragging] and must NOT replay the KÜPST wash.
    const daySlider = page.locator("[data-solar-strip]").getByRole("slider");
    const sliderBox = (await daySlider.boundingBox())!;
    await page.mouse.move(
        sliderBox.x + sliderBox.width * 0.4,
        sliderBox.y + sliderBox.height / 2,
    );
    await page.mouse.down();
    await page.mouse.move(
        sliderBox.x + sliderBox.width * 0.55,
        sliderBox.y + sliderBox.height / 2,
    );
    await page.mouse.up();
    expect(await washStarts()).toHaveLength(1);

    // Switching back to Aynı bırak updates KÜPST immediately and genuinely starts a second animation.
    await keepBtn.click();
    await expect(keepBtn).toHaveAttribute("aria-pressed", "true");
    await expect(sentence).toContainText("Dengesizlik 2.794 TL, KÜPST 455 TL");
    await expect.poll(async () => (await washStarts()).length).toBe(2);

    // Leaving the fault scenario clears any active KÜPST wash without starting another.
    await section.getByRole("button", { name: "Beklenmeyen bulut" }).click();
    await expect(section.locator(".solar-settle-wash")).toHaveCount(0);
    expect(await washStarts()).toHaveLength(2);

    // Under prefers-reduced-motion: reduce, totals update immediately without rendering the underlay,
    // and switching back to no-preference never replays a stale wash.
    await page.emulateMedia({ reducedMotion: "reduce" });
    await faultBtn.click();
    await reviseBtn.click();
    await expect(sentence).toContainText("Dengesizlik 2.794 TL, KÜPST 157 TL");
    await expect(section.locator(".solar-settle-wash")).toHaveCount(0);
    expect(await washStarts()).toHaveLength(2);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await expect(section.locator(".solar-settle-wash")).toHaveCount(0);
    expect(await washStarts()).toHaveLength(2);
});

test.describe("hour price on a phone", () => {
    test.use({
        hasTouch: true,
        viewport: { width: 390, height: 844 },
        reducedMotion: "reduce",
    });
    test("a tap revises the plan without moving the imbalance bars", async ({
        page,
    }) => {
        await page.emulateMedia({ colorScheme: "dark" });
        await page.clock.setFixedTime(new Date("2027-01-02T19:00Z"));
        await page.goto("/tr/");
        const section = page.getByRole("region", { name: /Aynı 1 MWh/ });
        const sentence = section.locator("[aria-live]");
        await section.getByRole("button", { name: "İstasyon arızası" }).tap();
        await expect(sentence).toContainText(
            "Dengesizlik 2.794 TL, KÜPST 455 TL",
        );
        const bar = section
            .locator("time")
            .filter({ hasText: "12" })
            .locator("+ i");
        const height = (await bar.boundingBox())!.height;
        expect(height).toBeGreaterThan(0);
        await section.getByRole("button", { name: "KGÜP’ü düşür" }).tap();
        await expect(sentence).toContainText(
            "Dengesizlik 2.794 TL, KÜPST 157 TL",
        );
        expect((await bar.boundingBox())!.height).toBe(height);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(390);
        expect(await accessibilityViolations(page)).toEqual([]);
        await section.getByRole("button", { name: "Aynı bırak" }).tap();
        await expect(sentence).toContainText("KÜPST 455 TL");
        await section.getByRole("button", { name: "Beklenmeyen bulut" }).tap();
        await expect(
            section.getByRole("group", { name: "Arıza sonrası plan" }),
        ).toHaveCount(0);
    });
    test("the dated prices and four deadlines are readable without scripts", async ({
        browser,
        baseURL,
    }) => {
        const page = await browser.newPage({
            baseURL,
            javaScriptEnabled: false,
            viewport: { width: 390, height: 844 },
        });
        try {
            await page.goto("/tr/");
            const section = page.getByRole("region", { name: /Aynı 1 MWh/ });
            await expect(section).toContainText("saat 16’da 1.476 TL");
            await expect(section.getByRole("button")).toHaveCount(0);
            await expect(page.locator("#how")).toContainText(
                "24 saati kopyala (MWh)",
            );
            await expect(page.locator("#how")).toContainText("TPYS");
            await expect(
                page.getByRole("heading", { name: "Duruş kontrolü" }),
            ).toBeVisible();
            await expect(
                page.getByRole("heading", {
                    name: "Lisanslı, toplayıcıyla çalışıyor",
                }),
            ).toBeVisible();
            await page.goto("/");
            await expect(page.locator("#hour-cost")).toHaveCount(0);
            await expect(page.locator("#how")).toContainText(
                "Copy 24 hours (MWh)",
            );
            await expect(
                page.getByText("Updated forecast", { exact: false }),
            ).toBeVisible();
            await expect(
                page.getByRole("heading", { name: /with an aggregator/ }),
            ).toBeVisible();
            await expect(page.getByText(/KÜPST/)).toHaveCount(0);
        } finally {
            await page.close();
        }
    });
});
