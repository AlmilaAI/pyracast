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
        const { netLoss: priced } = imbalanceOfHour(
            { ...row, soldMwh, producedMwh, inGroup: false },
            imbalanceRules(rules, row.direction, date)!,
        );
        const netLoss = priced!;
        const { amount } = kupstOfHour(
            { ...row, planMwh, producedMwh },
            kupstRules(rules, "licensed", false, date)!,
        );
        const [imbalance, kupst, sum] = [netLoss, amount, netLoss + amount].map(
            (n) => lira.format(n),
        );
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
    const [imbalance, kupst] = [loss, charge].map((n) => lira.format(n));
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
            const imbalance = bill.locator('[data-cost-hour="12"] i').first();
            const height = (await imbalance.boundingBox())!.height;
            expect(height).toBeGreaterThan(0);
            await select("KGÜP’ü düşür");
            await checkBill(page, fault, true);
            expect((await imbalance.boundingBox())!.height).toBe(height);
            await expect(bill.locator("[aria-live]")).toContainText(
                "KÜPST 335 → 124 TL",
            );
            await expect(bill).toContainText("Satış değişmedi.");
            await select(width === 390 ? "Arıza" : "İstasyon arızası");
            await expect(
                bill.getByRole("button", { name: "KGÜP’ü düşür" }),
            ).toHaveAttribute("aria-pressed", "true");
            await select("Aynı bırak");
            await checkBill(page, fault);
            expect((await imbalance.boundingBox())!.height).toBe(height);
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
        "Imbalance 2,427 TL",
    );
    await bill.getByRole("button", { name: "Station outage" }).click();
    await bill.getByRole("button", { name: "Lower KGÜP" }).click();
    await expect(bill.locator("[aria-live]")).toContainText(
        "KÜPST 335 → 124 TL",
    );
    await page.getByRole("link", { name: /Find your plant ↑/ }).click();
    await expect(page.locator("#plant")).toBeFocused();
});
test("the two languages show the bill and the market gates without scripts", async ({
    browser,
}) => {
    const context = await browser.newContext({
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();
        for (const path of ["/tr/", "/"]) {
            await page.goto(path + "#hour-cost");
            await staticBill(page);
            if (path === "/tr/") {
                await expect(page.locator("#how")).toContainText("TPYS");
                await expect(
                    page.getByRole("heading", { name: "Duruş kontrolü" }),
                ).toBeVisible();
            } else {
                await expect(
                    page.getByText("Updated forecast", { exact: false }),
                ).toBeVisible();
            }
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
    } finally {
        await context.close();
    }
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
    await expect(
        page.locator("#hour-cost").getByRole("heading"),
    ).toBeInViewport({ ratio: 1 });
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
    await expect(bill.getByRole("heading")).toBeInViewport({ ratio: 1 });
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
            for (let i = sheet.cssRules.length - 1; i >= 0; i--) {
                const rule = sheet.cssRules[i]!;
                if (
                    rule instanceof CSSStyleRule &&
                    rule.selectorText.endsWith(" button") &&
                    rule.style.minHeight === "44px" &&
                    !rule.selectorText.includes("day-story")
                )
                    sheet.deleteRule(i);
            }
        }
    });
    // Removing the reset can also change the height of the opening.
    await page
        .locator("#home-story")
        .evaluate((el) => el.scrollIntoView({ block: "end" }));
    const extra = bill.getByRole("button", { name: "1 MWh fazla" });
    await expect(extra).toBeInViewport({ ratio: 1 });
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

test("only KÜPST flashes once per plan change and clears after the animation", async ({
    page,
}) => {
    const bill = await reachBill(page);
    const starts = await bill.evaluateHandle((el) => {
        const events: {
            name: string;
            duration: string;
            direction: boolean;
            label: string;
            swatch: string;
        }[] = [];
        el.addEventListener("animationstart", (event) => {
            if (!(event instanceof AnimationEvent)) return;
            const target = event.target;
            if (
                !(target instanceof HTMLElement) ||
                !target.matches(".solar-settle-wash")
            )
                return;
            events.push({
                name: event.animationName,
                duration: getComputedStyle(target).animationDuration,
                direction: target.hasAttribute("data-dir"),
                label: target.parentElement!.innerText,
                swatch: getComputedStyle(target, "::before").content,
            });
        });
        return events;
    });
    const count = () => starts.evaluate((events) => events.length);
    const wash = bill.locator(".solar-settle-wash");
    const faultButton = bill.getByRole("button", { name: "İstasyon arızası" });
    const revise = bill.getByRole("button", { name: "KGÜP’ü düşür" });
    const keep = bill.getByRole("button", { name: "Aynı bırak" });
    await faultButton.click();
    await expect(wash).toHaveCount(0);
    expect(await count()).toBe(0);
    await revise.click();
    await expect.poll(count, { timeout: 3000 }).toBe(1);
    await expect(wash).toHaveCount(0);
    await revise.click();
    await faultButton.click();
    await expect(revise).toHaveAttribute("aria-pressed", "true");
    await expect(keep).toHaveAttribute("aria-pressed", "false");
    const axis = page.locator("[data-solar-strip]").getByRole("slider");
    await axis.scrollIntoViewIfNeeded();
    const box = (await axis.boundingBox())!;
    const y = box.y + box.height / 2;
    await page.mouse.move(box.x + box.width * 0.4, y);
    await page.mouse.down();
    const value = await axis.inputValue();
    await page.mouse.move(box.x + box.width * 0.55, y, { steps: 4 });
    await page.mouse.up();
    await expect(axis).not.toHaveValue(value);
    await page
        .locator("#home-story")
        .evaluate((el) => el.scrollIntoView({ block: "end" }));
    await expect(bill.getByRole("heading")).toBeInViewport();
    expect(await count()).toBe(1);
    await keep.click();
    await expect(keep).toHaveAttribute("aria-pressed", "true");
    await expect.poll(count, { timeout: 3000 }).toBe(2);
    await bill.getByRole("button", { name: "Beklenmeyen bulut" }).click();
    await expect(wash).toHaveCount(0);
    expect(await starts.jsonValue()).toEqual(
        ["KÜPST 335 → 124 TL", "KÜPST 335 TL"].map((label) => ({
            name: "solarSettleWash",
            duration: "0.4s",
            direction: false,
            label,
            swatch: "none",
        })),
    );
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
        for (const heading of await sections.all()) {
            await heading.scrollIntoViewIfNeeded();
            await expect(heading).toBeInViewport({ ratio: 1 });
        }
    }
});
test("the field stays a still picture behind the sticky chapters", async ({
    page,
}) => {
    await page.goto("/tr/");
    const story = page.locator("#home-story");
    await expect(story.locator(".day-stage")).toHaveCSS("position", "sticky");
    await story.evaluate((el) => el.scrollIntoView());
    await expect(story.locator("canvas")).toHaveCount(0);
    await expect(story.locator(".day-chapter").first()).toHaveCSS(
        "background-image",
        /story-wide.webp/,
    );
    await story.evaluate((el) => el.scrollIntoView({ block: "end" }));
    await expect(story.locator(".day-bill")).not.toHaveCSS(
        "background-image",
        /story-.*webp/,
    );
});

test("a height change never moves a reader away from where they are", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const settle = () =>
        page.evaluate(
            () =>
                new Promise<number>((done) =>
                    requestAnimationFrame(() =>
                        requestAnimationFrame(() => done(window.scrollY)),
                    ),
                ),
        );
    for (const path of ["/tr/", "/"]) {
        await page.goto(path + "#hour-cost");
        const bill = page.locator("#hour-cost");
        await expect(
            bill.getByRole("button", { name: /^09:00/ }),
        ).toBeVisible();
        await expect(bill.getByRole("heading")).toBeInViewport({ ratio: 1 });
        const end = await settle();
        // The opening, then partway through the bill as a phone's toolbar moves.
        for (const place of [0, end - 100]) {
            await page.evaluate((top) => window.scrollTo(0, top), place);
            const before = await settle();
            await page.setViewportSize({ width: 390, height: 820 });
            expect(await settle(), path).toBe(before);
            await page.setViewportSize({ width: 390, height: 844 });
            expect(await settle(), path).toBe(before);
        }
        // Nor does a change of layout, once the bill is left behind.
        await page.evaluate(() => window.scrollTo(0, 0));
        await settle();
        for (const size of [
            { width: 1080, height: 2160 },
            { width: 390, height: 844 },
        ]) {
            await page.setViewportSize(size);
            expect(await settle(), path).toBe(0);
        }
    }
});

test("a change of layout keeps the bill for a reader without its link", async ({
    page,
}) => {
    for (const path of ["/tr/", "/"])
        for (const [from, to] of [
            [
                { width: 390, height: 844 },
                { width: 390, height: 700 },
            ],
            [
                { width: 1440, height: 900 },
                { width: 1440, height: 600 },
            ],
            [
                { width: 1080, height: 2160 },
                { width: 390, height: 844 },
            ],
        ] as const) {
            await page.setViewportSize(from);
            await page.goto(path);
            const heading = page.locator("#hour-cost").getByRole("heading");
            await page
                .locator("#home-story[data-ready]")
                .evaluate((el) => el.scrollIntoView({ block: "end" }));
            await expect(heading).toBeInViewport({ ratio: 1 });
            await page.evaluate(
                () =>
                    new Promise((done) =>
                        requestAnimationFrame(() => setTimeout(done, 100)),
                    ),
            );
            await page.setViewportSize(to);
            await expect(heading).toBeInViewport({ ratio: 1 });
        }
});

test("tall windows stack all chapters and keep the bill reachable across resizes", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1080, height: 2160 });
    await page.goto("/tr/#hour-cost");
    const story = page.locator("#home-story");
    const bill = page.locator("#hour-cost");
    const headings = story.getByRole("heading");
    await expect(bill.getByRole("button", { name: /^09:00/ })).toBeVisible();
    for (const width of [1080, 3840]) {
        await page.setViewportSize({ width, height: 2160 });
        await expect(story.locator(".day-stage")).toHaveCSS(
            "position",
            "relative",
        );
        await expect(headings).toHaveCount(4);
        await expect
            .poll(() =>
                headings.evaluateAll((nodes) =>
                    nodes.every(
                        (node, i) =>
                            !i ||
                            node.getBoundingClientRect().top >=
                                nodes[i - 1]!.getBoundingClientRect().bottom,
                    ),
                ),
            )
            .toBe(true);
        for (let i = 0; i < 4; i++) {
            await expect(headings.nth(i).locator("xpath=../..")).toHaveCSS(
                "opacity",
                "1",
            );
        }
        await expect(bill.getByRole("heading")).toBeInViewport({ ratio: 1 });
        await bill.getByRole("button", { name: /^09:00/ }).click();
        await expect(bill.locator(".day-reading")).toContainText("09:00–10:00");
        await page.setViewportSize({ width: 390, height: 844 });
        await expect(story.locator(".day-stage")).toHaveCSS(
            "position",
            "sticky",
        );
        await expect(bill.getByRole("heading")).toBeInViewport({ ratio: 1 });
    }
});

for (const [width, height] of [
    [390, 844],
    [1440, 900],
] as const) {
    test.describe(`around the story at ${width}`, () => {
        test.use({ viewport: { width, height } });

        test("links below the story land on their heading", async ({
            page,
        }) => {
            for (const path of ["/tr/", "/"])
                for (const id of ["how", "comparison"]) {
                    await page.goto("about:blank");
                    await page.goto(path + "#" + id);
                    await expect(
                        page.locator("#home-story[data-ready]"),
                    ).toBeAttached();
                    const target = page.locator("#" + id);
                    await expect(
                        target.getByRole("heading").first(),
                    ).toBeInViewport({ ratio: 1 });
                    expect(
                        (await target.boundingBox())!.y,
                        path + id,
                    ).toBeGreaterThanOrEqual(-1);
                }
        });

        test("Tab from an earlier chapter brings the bill with it", async ({
            page,
        }) => {
            for (const path of ["/tr/", "/"])
                for (const step of [0.3, 0.6]) {
                    await page.goto(path);
                    const story = page.locator("#home-story[data-ready]");
                    await story.evaluate((node: HTMLElement, step) => {
                        const { top, height } = node.getBoundingClientRect();
                        window.scrollBy(
                            0,
                            top + (height - window.innerHeight) * step,
                        );
                        node.tabIndex = -1;
                        node.focus({ preventScroll: true });
                    }, step);
                    await expect(story.locator(".day-pages")).toHaveAttribute(
                        "data-page",
                        step === 0.3 ? "1" : "2",
                    );
                    await page.keyboard.press("Tab");
                    const bill = page.locator("#hour-cost");
                    const first = bill.getByRole("button").first();
                    await expect(first).toBeFocused();
                    await expect(story.locator(".day-pages")).toHaveAttribute(
                        "data-page",
                        "3",
                    );
                    await expect(bill.getByRole("heading")).toBeInViewport({
                        ratio: 1,
                    });
                }
        });

        test("the keyboard brings the whole bill back from below", async ({
            page,
        }) => {
            for (const path of ["/tr/", "/"]) {
                await page.goto(path);
                const story = page.locator("#home-story[data-ready]");
                const bill = page.locator("#hour-cost");
                const past = (share: number) =>
                    story.evaluate((el, share) => {
                        window.scrollBy(
                            0,
                            el.getBoundingClientRect().bottom -
                                window.innerHeight * share,
                        );
                        return window.scrollY;
                    }, share);
                await past(0.95);
                await expect(story.locator(".day-pages")).toHaveAttribute(
                    "data-page",
                    "3",
                );
                // A pointer must not have the page move under it.
                const before = await past(0.95);
                const choice = bill.getByRole("button", { name: /1 MWh/ });
                await choice.last().click();
                await expect(choice.last()).toHaveAttribute(
                    "aria-pressed",
                    "true",
                );
                expect(await page.evaluate(() => window.scrollY)).toBe(before);
                await past(0.5);
                await page
                    .locator(".day-next a")
                    .first()
                    .evaluate((el: HTMLElement) =>
                        el.focus({ preventScroll: true }),
                    );
                await page.keyboard.press("Shift+Tab");
                await expect(bill.getByRole("heading")).toBeInViewport({
                    ratio: 1,
                });
            }
        });

        test("the story pictures wait for a visitor who scrolls there", async ({
            page,
        }) => {
            const pictures: string[] = [];
            page.on("request", (request) => {
                const name = new URL(request.url()).pathname;
                if (name.startsWith("/solar/story-")) pictures.push(name);
            });
            const field = `/solar/story-${width === 390 ? "phone" : "wide"}.webp`;
            for (const path of ["/tr/", "/"]) {
                pictures.length = 0;
                await page.goto(path, { waitUntil: "networkidle" });
                await expect(
                    page.locator("#home-story[data-ready]"),
                ).toBeAttached();
                expect(pictures, path).toEqual([]);
                await page
                    .locator("#home-story")
                    .evaluate((el) => el.scrollIntoView());
                await expect
                    .poll(() => [...pictures].sort())
                    .toEqual([field, "/solar/story-sun.webp"].sort());
            }
        });
    });
}
