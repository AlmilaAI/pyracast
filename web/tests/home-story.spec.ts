import { test, expect, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { readBundle } from "../src/lib/content/store";
import { imbalanceOfHour, imbalanceRules } from "../src/lib/imbalance";
import { kupstOfHour, kupstRules } from "../src/lib/kupst";
import { marketHours } from "../src/features/public-site/instruments/market-days";

const date = "2026-12-10";
const sales = [3.51, 4.15, 4, 3.84, 3.91, 4.12, 4.02, 2.05];
const cloud = [0, 0, 0, -0.5, -2, -1.5, -0.5, 0];
const fault = [0, 0, -1, -0.96, -0.98, 0, 0, 0];
const lira = new Intl.NumberFormat("tr-TR", { maximumFractionDigits: 0 });

function parts(loss: number, charge: number) {
    const total = Math.round(loss + charge);
    // Check the nearest integer pair constrained to sum to the bill.
    const imbalance = Math.round((total + loss - charge) / 2);
    return [imbalance, total - imbalance, total].map((n) => lira.format(n));
}

async function checkBill(page: Page, changes: number[], revised = false) {
    const { rules } = readBundle().ruleData;
    const bill = page.locator("#hour-cost");
    const summary = bill.locator("[aria-live]");
    let loss = 0;
    let charge = 0;
    for (const [i, row] of marketHours(date, 9, 16).entries()) {
        const soldMwh = sales[i]!;
        const producedMwh = Number((soldMwh + changes[i]!).toFixed(2));
        const planMwh = revised && row.hour > 11 ? producedMwh : soldMwh;
        const { netLoss } = imbalanceOfHour(
            { ...row, soldMwh, producedMwh, inGroup: false },
            imbalanceRules(rules, row.direction, date)!,
        );
        const { amount } = kupstOfHour(
            { ...row, planMwh, producedMwh },
            kupstRules(rules, "licensed", false, date)!,
        );
        const [imbalance, kupst, sum] = parts(netLoss, amount);
        await expect(
            bill.locator(".day-column button").nth(i),
        ).toHaveAccessibleName(
            new RegExp(
                `Dengesizlik ${imbalance} TL, KÜPST ${kupst} TL, ${sum} TL,`.replaceAll(
                    ".",
                    "\\.",
                ),
            ),
        );
        loss += netLoss;
        charge += amount;
        await expect(
            bill.locator(`[data-cost-hour="${row.hour}"] b`),
        ).toHaveText(lira.format(amount + netLoss));
    }
    await expect(summary).toContainText(
        "· " + lira.format(charge + loss) + " TL",
    );
    const [imbalance, kupst] = parts(loss, charge);
    await expect(summary).toContainText("Dengesizlik " + imbalance + " TL");
    await expect(summary).toContainText(
        (revised ? "→ " : "KÜPST ") + kupst + " TL",
    );
}

async function reachBill(page: Page) {
    await page.goto("/tr/");
    const story = page.locator("#home-story");
    await expect(
        story.getByRole("group", { name: "Üretim senaryosu" }),
    ).toBeVisible();
    await story.evaluate((node) => node.scrollIntoView({ block: "end" }));
    return page.locator("#hour-cost");
}

for (const [width, height] of [
    [390, 844],
    [1366, 650],
    [1440, 900],
    [1920, 1080],
] as const) {
    test.describe(`one day at ${width}`, () => {
        test.use({ viewport: { width, height }, hasTouch: width === 390 });
        test("each case fits and settles at the calculator's prices", async ({
            page,
        }) => {
            const bill = await reachBill(page);
            const story = page.locator("#home-story");
            expect((await story.boundingBox())!.height).toBeLessThanOrEqual(
                width === 390 ? 2300 : 2200,
            );
            const select = async (name: string) => {
                const button = bill.getByRole("button", {
                    name: ["KGÜP’ü düşür", "Aynı bırak"].includes(name)
                        ? name
                        : name + " · Üretim senaryosu",
                    exact: true,
                });
                await expect(button).toBeInViewport({ ratio: 1 });
                if (width === 390) await button.tap();
                else await button.click();
                await expect(button).toHaveAttribute("aria-pressed", "true");
                await expect(bill.getByRole("heading")).toBeInViewport({
                    ratio: 1,
                });
                await expect(
                    bill.getByRole("group", { name: "Üretim senaryosu" }),
                ).toBeInViewport({ ratio: 1 });
            };
            await expect(bill.locator("[aria-live]")).toContainText(
                "4,5 MWh eksik · 2.975 TL",
            );
            await checkBill(page, cloud);
            await select("1 MWh eksik");
            await checkBill(
                page,
                sales.map(() => -1),
            );
            await select("1 MWh fazla");
            await checkBill(
                page,
                sales.map(() => 1),
            );
            await select(width === 390 ? "Arıza" : "İstasyon arızası");
            await checkBill(page, fault);
            await select("KGÜP’ü düşür");
            await checkBill(page, fault, true);
            await expect(bill.locator("[aria-live]")).toContainText(
                "KÜPST 335 → 124 TL",
            );
            await expect(bill).toContainText("Satış değişmedi.");
            await select(width === 390 ? "Arıza" : "İstasyon arızası");
            await expect(
                bill.getByRole("button", { name: "KGÜP’ü düşür" }),
            ).toHaveAttribute("aria-pressed", "true");
            await select("Aynı bırak");
            await select(width === 390 ? "Bulut" : "Beklenmeyen bulut");
            await expect(
                bill.getByRole("group", { name: "Arıza sonrası plan" }),
            ).toHaveCount(0);
            const hour = bill.getByRole("button", { name: /^14:00/ });
            if (width === 390) await hour.tap();
            else await hour.focus();
            await expect(
                bill.getByText(/PTF 3.323,69 .*SMF 3.688/),
            ).toBeVisible();
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
        });
    });
}

test("keyboard follows the four chapters and revises only the plan", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.clock.setFixedTime(new Date("2027-01-02T09:00Z"));
    const bill = await reachBill(page);
    await expect(page.locator("#home-story .day-stage")).toHaveCSS(
        "position",
        "relative",
    );
    const faultButton = bill.getByRole("button", { name: "İstasyon arızası" });
    await faultButton.press("Space");
    await page.keyboard.press("Tab");
    await page.keyboard.press("Enter");
    await expect(bill.locator("[aria-live]")).toContainText(
        "KÜPST 335 → 124 TL",
    );
    await expect(bill.locator(".solar-settle-wash")).toHaveCount(0);
    await expect(bill.getByRole("link")).toHaveAttribute(
        "href",
        "/tr/hesapla/kupst/",
    );
    expect(await accessibilityViolations(page, "#home-story")).toEqual([]);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await bill.getByRole("button", { name: "Aynı bırak" }).press("Space");
    await expect(bill.locator("[aria-live]")).toContainText("KÜPST 335 TL");
    await expect(bill.locator(".solar-settle-wash")).toHaveCount(0);
});
test("English uses the same day and gives a direct path to the finder", async ({
    page,
}) => {
    await page.goto("/");
    const story = page.locator("#home-story");
    await expect(story).toContainText("10 December 2026");
    await expect(
        story.getByRole("group", { name: "Output scenario" }),
    ).toBeVisible();
    await story.evaluate((el) => el.scrollIntoView({ block: "end" }));
    const bill = page.locator("#hour-cost");
    await expect(bill.locator("[aria-live]")).toContainText(
        "4.5 MWh short · 2,975 TL",
    );
    await expect(bill.locator("[aria-live]")).toContainText(
        "Imbalance 2,426 TL",
    );
    await bill.getByRole("button", { name: "Station outage" }).click();
    await bill.getByRole("button", { name: "Lower KGÜP" }).click();
    await expect(bill.locator("[aria-live]")).toContainText(
        "KÜPST 335 → 124 TL",
    );
    await page.getByRole("link", { name: /Find your plant ↑/ }).click();
    await expect(page.locator("#plant")).toBeFocused();
});
test.describe("stacked chapters", () => {
    test.use({
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    test("the two languages show the bill and the market gates without scripts", async ({
        page,
    }) => {
        for (const path of ["/tr/", "/"]) {
            await page.goto(path + "#hour-cost");
            await staticBill(page);
            const story = page.locator("#home-story");
            await expect(story.getByRole("heading")).toHaveCount(4);
            await expect(story).toContainText("12:30");
            await expect(story).toContainText("15:30 KGÜP");
            await expect(story).toContainText(
                path === "/tr/" ? "2.975 TL" : "2,975 TL",
            );
            await expect(story.getByRole("button")).toHaveCount(0);
            await expect(page.locator("#how")).toContainText(
                path === "/tr/"
                    ? "24 saati kopyala (MWh)"
                    : "Copy 24 hours (MWh)",
            );
            await expect(
                page.getByRole("heading", {
                    name:
                        path === "/tr/"
                            ? /Lisanslı, toplayıcıyla çalışıyor/
                            : /with an aggregator/,
                }),
            ).toBeVisible();
        }
    });
});

test("scrolling back restores each whole heading and short or printed pages stack them", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/tr/");
    const story = page.locator("#home-story");
    const headings = story.getByRole("heading");
    await expect(headings).toHaveCount(4);
    await expect(
        story.getByRole("group", { name: "Üretim senaryosu" }),
    ).toBeVisible();
    for (const [index, step] of [
        [0, 0],
        [1, 0.3],
        [2, 0.7],
        [3, 1],
        [2, 0.7],
        [1, 0.3],
        [0, 0],
    ] as const) {
        await story.evaluate(
            (node, step) =>
                window.scrollBy(
                    0,
                    node.getBoundingClientRect().top +
                        (node.getBoundingClientRect().height -
                            window.innerHeight) *
                            step,
                ),
            step,
        );
        await expect(headings.nth(index).locator("xpath=../..")).toHaveCSS(
            "opacity",
            "1",
        );
        await expect(headings.nth(index)).toBeInViewport({ ratio: 1 });
    }
    await page
        .locator("#hour-cost")
        .getByRole("button", { name: /^09:00/ })
        .focus();
    await expect(page.locator("#hour-cost")).toHaveCSS("opacity", "1");
    const stacked = async () => {
        const bounds = await headings.evaluateAll((nodes) =>
            nodes.map((node) => node.getBoundingClientRect().top),
        );
        expect(bounds.every((top, i) => i === 0 || top > bounds[i - 1]!)).toBe(
            true,
        );
    };
    await page.setViewportSize({ width: 720, height: 450 });
    await stacked();
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.emulateMedia({ media: "print" });
    await stacked();
});

test("the Turkish phone bill exposes its visible case names", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const bill = await reachBill(page);
    await expect(bill).toHaveCSS("opacity", "1");
    expect(await accessibilityViolations(page, "#home-story")).toEqual([]);
    const reading = await bill.locator(".day-columns").ariaSnapshot();
    expect(reading.split("13:00–14:00")).toHaveLength(2);
    await expect(
        bill.getByRole("button", {
            name: "Arıza · Üretim senaryosu",
            exact: true,
        }),
    ).toBeVisible();
});

test("the bill fragment opens the interactive ledger in both languages", async ({
    page,
}) => {
    for (const path of ["/tr/", "/"]) {
        await page.goto(path + "#hour-cost");
        const bill = page.locator("#hour-cost");
        await expect(bill).toHaveCSS("opacity", "1");
        await expect(bill.getByRole("heading")).toBeInViewport({ ratio: 1 });
        await bill.getByRole("button", { name: /^09:00/ }).click();
        await expect(bill.locator(".day-reading")).toContainText("09:00–10:00");
    }
});

test("the chart and choices work without the home button reset", async ({
    page,
}) => {
    const bill = await reachBill(page);
    await page.evaluate(() => {
        for (const sheet of document.styleSheets) {
            if (
                Array.from(sheet.cssRules).some(
                    (rule) =>
                        rule instanceof CSSStyleRule &&
                        rule.selectorText.endsWith(" button") &&
                        rule.style.minHeight === "44px" &&
                        !rule.selectorText.includes("day-story"),
                )
            )
                sheet.disabled = true;
        }
    });
    const extra = bill.getByRole("button", { name: "1 MWh fazla" });
    await expect(bill.getByRole("button", { name: /^09:00/ })).toHaveCSS(
        "background-color",
        "rgba(0, 0, 0, 0)",
    );
    await expect(extra).toHaveCSS("min-height", "44px");
    await expect(extra).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
    await extra.click();
    await expect(bill.locator(".day-energy b").first()).toHaveText("4,51");
    await expect(
        bill.getByRole("button", { name: /^09:00/ }),
    ).toHaveAccessibleName(/Satış 3,51 MWh, KGÜP 3,51 MWh, Üretim 4,51 MWh/);
    await expect(
        bill.locator(".day-money").getByText("TL", { exact: true }),
    ).toBeVisible();
});

test("the plan highlight adds no imbalance swatch", async ({ page }) => {
    const bill = await reachBill(page);
    await bill.getByRole("button", { name: "İstasyon arızası" }).click();
    const swatch = bill.evaluate(
        (el) =>
            new Promise<string>((resolve) => {
                el.addEventListener("animationstart", (event) => {
                    if (
                        event.target instanceof HTMLElement &&
                        event.target.matches(".solar-settle-wash")
                    )
                        resolve(
                            getComputedStyle(event.target, "::before").content,
                        );
                });
            }),
    );
    await bill.getByRole("button", { name: "KGÜP’ü düşür" }).click();
    expect(await swatch).toBe("none");
});

async function staticBill(page: Page) {
    const bill = page.locator("#hour-cost");
    await expect(bill.getByRole("heading")).toBeInViewport();
    await expect(bill.getByRole("button")).toHaveCount(0);
    const reading = await bill.locator(".day-columns").ariaSnapshot();
    for (let h = 9; h <= 16; h++) {
        const span = String(h).padStart(2, "0") + ":00–" + (h + 1) + ":00";
        expect(reading.split(span)).toHaveLength(2);
        expect(reading.split(span)[1]!.split("PTF")[0]).toMatch(
            /MWh.*KÜPST .* TL, .* TL/,
        );
    }
}
test("failed script delivery leaves both fragments and all chapters readable", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.route("**/*", (route) =>
        route.request().resourceType() === "script"
            ? route.abort()
            : route.continue(),
    );
    for (const path of ["/tr/", "/"]) {
        await page.goto(path + "#hour-cost");
        const sections = page.locator("#home-story").getByRole("heading");
        const positions = await sections.evaluateAll((els) =>
            els.map((el) => el.getBoundingClientRect().y),
        );
        expect(positions).toHaveLength(4);
        expect(positions.every((y, i) => !i || y > positions[i - 1]!)).toBe(
            true,
        );
        await staticBill(page);
    }
});
test("the field is static and the sticky scene only starts after hydration", async ({
    page,
}) => {
    await page.goto("/tr/");
    const story = page.locator("#home-story");
    await expect(story.locator(".day-stage")).toHaveCSS("position", "sticky");
    await story.evaluate((el) => el.scrollIntoView());
    await expect(story.locator("canvas")).toHaveCount(0);
    await expect(story.locator(".day-ground")).toBeVisible();
    await story.evaluate((el) => el.scrollIntoView({ block: "end" }));
    await expect(story.locator(".day-ground")).not.toBeVisible();
});
