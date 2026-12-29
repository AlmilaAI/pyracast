import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import budget from "../bundle-budget.json";
import { gzipBytes } from "../testing/bundle-budget";
import {
    DEFAULT_STATE,
    evaluateOutage as evaluate,
    type OutageInput,
    formatDecimalTr,
    formatLossMwhTr,
    normalizeWindow,
} from "../src/features/public-site/instruments/outage-ripple/model";
import {
    outageRippleDescription,
    outageRipplePath,
    outageRippleTitle,
    outageRippleUpdated,
} from "../src/lib/outage-ripple-metadata";

import { readBundle } from "../src/lib/content/store";
import { deliveryGates } from "../src/features/public-site/instruments/gates";

const rules = readBundle().ruleData.rules;
const gates = deliveryGates(rules, "2026-12-31")!;
const evaluateOutage = (input: OutageInput) => evaluate(input, gates);

test("outage gates use delivery-day rules across the year boundary", () => {
    const key = "plan.intradayGateBeforeDelivery";
    const changed = {
        ...rules,
        [key]: [
            { ...rules[key]![0], validFrom: "2027-01-01", value: 90 },
            ...rules[key]!,
        ] as const,
    };
    const before = deliveryGates(changed, "2026-12-31")!;
    const after = deliveryGates(changed, "2027-01-01")!;
    const fault = {
        ...DEFAULT_STATE,
        faultStartMin: 10 * 60 + 30,
        reportDelayMin: 0,
    };
    expect(evaluate(fault, before).hours[12]!.gate).toBe("sale_and_plan");
    const latest = evaluate(fault, after);
    expect(latest.hours[12]!.gate).toBe("plan_only");
    expect(latest.handoffText).toContain("H−90");
    expect(
        evaluate({ ...fault, reportDelayMin: 30 }, after).hours[12]!.gate,
    ).toBe("locked");
    expect(
        evaluate(
            {
                ...fault,
                faultStartMin: 1435,
                expectedReturnMin: 1440,
                reportDelayMin: 10,
            },
            before,
        ).hours[0]!.gate,
    ).toBe("locked");
});

test("outage model evaluates 0-to-4 stations, exact rational rounding, daylight edge, and clamping", () => {
    const base = evaluateOutage(DEFAULT_STATE);
    expect(base.lostMw).toBe(10);
    expect(base.availableMw).toBe(30);
    expect(base.noticeClock).toBe("10:20");
    expect(base.dbp.tone).toBe("within");
    expect(base.dbp.deadlineClock).toBe("11:05");
    expect(base.lockedAffected).toContain(10);
    expect(base.planOnlyAffected).toContain(11);
    expect(base.saleAndPlanAffected).toEqual(expect.arrayContaining([12, 13]));
    expect(base.hasDaylightLoss).toBe(true);
    expect(base.lostTotalMwh).toBeGreaterThan(0);

    // Exact rational rounding: 06:00-06:15 (15/60 h) at 2.4 MW * 1/4 lost = 0.15 MWh -> rounds to 0.2 MWh.
    const quarterMorning = evaluateOutage({
        regime: "direct",
        tripped: [true, false, false, false],
        faultStartMin: 6 * 60,
        expectedReturnMin: 6 * 60 + 15,
        reportDelayMin: 10,
    });
    expect(quarterMorning.hours[6]!.lostMwh).toBeCloseTo(0.15, 10);
    expect(quarterMorning.lostTotalMwh).toBe(0.2);
    expect(formatDecimalTr(quarterMorning.lostTotalMwh)).toBe("0,2");

    // Tiny daylight loss (19:00-19:05, 0.4 MW * 1/4 * 5/60 = 0.00833 MWh) must NOT classify as night.
    const duskSliver = evaluateOutage({
        regime: "direct",
        tripped: [true, false, false, false],
        faultStartMin: 19 * 60,
        expectedReturnMin: 19 * 60 + 5,
        reportDelayMin: 10,
    });
    expect(duskSliver.hasDaylightLoss).toBe(true);
    expect(duskSliver.dbp.nightNote).toBeNull();
    expect(
        formatLossMwhTr(duskSliver.lostTotalMwh, duskSliver.hasDaylightLoss),
    ).toBe("<0,1 MWh");
    expect(duskSliver.handoffText).not.toContain("gün ışığı dışı");

    // 2 stations (20 MW) vs 3 stations (30 MW exact threshold) vs 4 stations (40 MW above threshold)
    const two = evaluateOutage({
        ...DEFAULT_STATE,
        regime: "direct",
        tripped: [true, true, false, false],
    });
    expect(two.lostMw).toBe(20);
    expect(two.dbp.mandatoryThresholdMet).toBe(false);

    const three = evaluateOutage({
        ...DEFAULT_STATE,
        regime: "direct",
        tripped: [true, true, true, false],
    });
    expect(three.lostMw).toBe(30);
    expect(three.dbp.mandatoryThresholdMet).toBe(true);
    expect(three.dbp.thresholdNote).toContain("30 MW tesis eşiğine ulaşıyor");

    const total = evaluateOutage({
        ...DEFAULT_STATE,
        regime: "direct",
        tripped: [true, true, true, true],
    });
    expect(total.lostMw).toBe(40);
    expect(total.availableMw).toBe(0);
    expect(total.dbp.thresholdNote).toContain("30 MW tesis eşiğini aşıyor");
    expect(total.hours[11]!.remainingMw).toBe(0);
    expect(total.hours[12]!.remainingMw).toBe(0);

    // 0 stations tripped -> neutral empty state
    const none = evaluateOutage({
        ...DEFAULT_STATE,
        tripped: [false, false, false, false],
    });
    expect(none.lostMw).toBe(0);
    expect(none.availableMw).toBe(40);
    expect(none.lostTotalMwh).toBe(0);
    expect(none.hasDaylightLoss).toBe(false);
    expect(none.dbp.tone).toBe("none");
    expect(none.dbp.headline).toBe("Arıza yok");

    // Clamping / auto-push when start >= return
    expect(normalizeWindow(14 * 60 + 30, 14 * 60, "start")).toEqual({
        faultStartMin: 14 * 60 + 30,
        expectedReturnMin: 14 * 60 + 45,
    });
    expect(normalizeWindow(14 * 60, 13 * 60, "end")).toEqual({
        faultStartMin: 14 * 60,
        expectedReturnMin: 14 * 60 + 5,
    });
    expect(normalizeWindow(23 * 60 + 55, 23 * 60, "start")).toEqual({
        faultStartMin: 23 * 60 + 55,
        expectedReturnMin: 24 * 60,
    });

    const invertedEval = evaluateOutage({
        ...DEFAULT_STATE,
        faultStartMin: 15 * 60,
        expectedReturnMin: 12 * 60,
    });
    expect(invertedEval.expectedReturnMin).toBeGreaterThan(
        invertedEval.faultStartMin,
    );
});

test("outage model enforces exact H-60/H-30 boundaries, 59/60/61 DBP cliff, conditional sub-threshold, and 24:00 span", () => {
    // Exact H-60 and H-30 equality boundaries for delivery hour 12 (720 min)
    const beforeH60 = evaluateOutage({
        ...DEFAULT_STATE,
        faultStartMin: 10 * 60 + 59,
        expectedReturnMin: 13 * 60,
        reportDelayMin: 0, // notice 10:59 (659) -> hour 12 sale+plan open
    });
    const atH60 = evaluateOutage({
        ...DEFAULT_STATE,
        faultStartMin: 11 * 60,
        expectedReturnMin: 13 * 60,
        reportDelayMin: 0, // notice 11:00 (660) -> hour 12 plan_only
    });
    const beforeH30 = evaluateOutage({
        ...DEFAULT_STATE,
        faultStartMin: 11 * 60 + 29,
        expectedReturnMin: 13 * 60,
        reportDelayMin: 0, // notice 11:29 (689) -> hour 12 plan_only
    });
    const atH30 = evaluateOutage({
        ...DEFAULT_STATE,
        faultStartMin: 11 * 60 + 30,
        expectedReturnMin: 13 * 60,
        reportDelayMin: 0, // notice 11:30 (690) -> hour 12 locked
    });
    expect(beforeH60.hours[12]!.gate).toBe("sale_and_plan");
    expect(atH60.hours[12]!.gate).toBe("plan_only");
    expect(beforeH30.hours[12]!.gate).toBe("plan_only");
    expect(atH30.hours[12]!.gate).toBe("locked");

    // 59 / 60 / 61-minute DBP cliff at >= 30 MW in both regimes
    for (const regime of ["direct", "aggregator"] as const) {
        const at59 = evaluateOutage({
            ...DEFAULT_STATE,
            regime,
            tripped: [true, true, true, false],
            reportDelayMin: 59,
        });
        const at60 = evaluateOutage({
            ...DEFAULT_STATE,
            regime,
            tripped: [true, true, true, false],
            reportDelayMin: 60,
        });
        const at61 = evaluateOutage({
            ...DEFAULT_STATE,
            regime,
            tripped: [true, true, true, false],
            reportDelayMin: 61,
        });
        expect(at59.dbp.tone, `${regime} at 59`).toBe("within");
        expect(at60.dbp.tone, `${regime} at 60`).toBe("boundary");
        expect(at61.dbp.tone, `${regime} at 61`).toBe("late");
        expect(at61.dbp.detail).toContain("1 Ocak 2027'den itibaren");
        expect(at61.handoffText).toContain("30 MW");
        expect(at61.handoffText).toContain("kamuya açıklanmadan işlem");
        expect(at61.handoffText).toContain("Neden:");
        expect(at61.handoffText).toContain(
            "TEİAŞ talimatı veya kısıt listesi KGÜP'ü daha erken kilitleyebilir.",
        );
    }

    // Sub-threshold direct (10 MW, 61 min) stays conditional on inside information
    const subDirectLate = evaluateOutage({
        ...DEFAULT_STATE,
        regime: "direct",
        tripped: [true, false, false, false],
        reportDelayMin: 61,
    });
    expect(subDirectLate.dbp.mandatoryThresholdMet).toBe(false);
    expect(subDirectLate.dbp.headline).toContain("Dâhilî bilgiyse");

    // Full-day fault prints 00:00–24:00 cleanly, never 00:00–00:00
    const fullDay = evaluateOutage({
        regime: "direct",
        tripped: [true, true, true, false],
        faultStartMin: 0,
        expectedReturnMin: 24 * 60,
        reportDelayMin: 15,
    });
    expect(fullDay.handoffText).toContain("Etkilenen saatler: 00:00–24:00");

    // Late-evening / midnight fault: 0.0 MWh lost yet DBP 1-hour rule still applies
    const nightFault = evaluateOutage({
        regime: "direct",
        tripped: [true, true, true, false],
        faultStartMin: 23 * 60 + 30,
        expectedReturnMin: 24 * 60,
        reportDelayMin: 15,
    });
    expect(nightFault.hasDaylightLoss).toBe(false);
    expect(formatDecimalTr(nightFault.lostTotalMwh)).toBe("0,0");
    expect(nightFault.dbp.deadlineClock).toBe("00:30 (ertesi gün)");
    expect(nightFault.dbp.deadlineNextDay).toBe(true);
    expect(nightFault.dbp.nightNote).toContain("gece ve tatil");
    expect(nightFault.affectedNightHours).toEqual([23]);
    expect(nightFault.handoffText).toContain("0,0 MWh");
});

test("outage route has valid redirects, sitemap, SEO metadata, cross-links and SSR without JS", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/tr/hesapla/ariza", {
        maxRedirects: 0,
    });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        outageRipplePath,
    );

    const switchEn = await request.get(`${outageRipplePath}?language=en`, {
        maxRedirects: 0,
    });
    expect(switchEn.status()).toBe(307);
    expect(new URL(switchEn.headers().location!, "http://x").pathname).toBe(
        "/",
    );

    const sitemap = await (await request.get("/sitemap.xml")).text();
    const entry = sitemap
        .split("<url>")
        .find((block) =>
            block.includes(
                `<loc>https://pyracast.app${outageRipplePath}</loc>`,
            ),
        );
    expect(entry).toContain(`<lastmod>${outageRippleUpdated}</lastmod>`);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();
        const response = await page.goto(outageRipplePath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        const body = await response!.text();
        expect(gzipBytes(body)).toBeLessThanOrEqual(
            budget.instruments.htmlGzip,
        );

        await expect(page).toHaveTitle(`${outageRippleTitle} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${outageRipplePath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            outageRippleDescription,
        );

        await expect(page.getByTestId("lost-mw")).toHaveText("10 MW");
        await expect(page.getByTestId("available-mw")).toHaveText("30 MW");
        await expect(
            page.getByRole("status", { name: "DBP bildirim durumu" }),
        ).toContainText("11:05");
        await expect(page.getByTestId("teias-caveat")).toContainText(
            "TEİAŞ talimatı veya kısıt listesi",
        );
        await expect(page.getByTestId("handoff-preview")).toContainText(
            "10 MW",
        );
        await expect(
            page.locator(
                '#ilgili-rehberler a[href="/tr/rehber/toplayiciyla-calisan-ges/"]',
            ),
        ).toBeVisible();
        await expect(
            page.locator('#ilgili-rehberler a[href="/tr/rehber/kgup/"]'),
        ).toBeVisible();
        await expect(
            page.locator('#ilgili-rehberler a[href="/tr/hesapla/kupst/"]'),
        ).toBeVisible();

        const jsonLd = await page
            .locator('script[type="application/ld+json"]')
            .textContent();
        const graph = JSON.parse(jsonLd || "{}")["@graph"] as {
            "@type": string;
        }[];
        expect(graph.some((n) => n["@type"] === "TechArticle")).toBe(true);
        expect(graph.some((n) => n["@type"] === "WebApplication")).toBe(true);
        expect(graph.some((n) => n["@type"] === "BreadcrumbList")).toBe(true);
    } finally {
        await context.close();
    }
});

test("interactive simulator handles breakers, regime toggle, 59/60/61 DBP cliff, clipboard and fallback", async ({
    page,
}) => {
    const cspViolations: string[] = [];
    await page.addInitScript(() => {
        const list: string[] = [];
        (window as unknown as { __csp: string[] }).__csp = list;
        document.addEventListener("securitypolicyviolation", (event) => {
            list.push(`${event.violatedDirective}:${event.blockedURI}`);
        });
        let copied = "";
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    copied = text;
                    return Promise.resolve();
                },
                readCopied: () => copied,
            },
        });
    });

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(outageRipplePath);
    await expect(
        page.getByRole("button", { name: "Toplayıcı altında" }),
    ).toBeEnabled();
    await expect(page.getByTestId("lost-mw")).toHaveText("10 MW");

    const dbpStatus = page.getByRole("status", { name: "DBP bildirim durumu" });

    // Flip all 4 stations off -> 40 MW total outage
    for (const name of ["Köşk 2", "Köşk 3", "Köşk 4"]) {
        await page.getByRole("button", { name: new RegExp(name) }).click();
    }
    await expect(page.getByTestId("lost-mw")).toHaveText("40 MW");
    await expect(page.getByTestId("available-mw")).toHaveText("0 MW");

    // Switch to direct sales regime and test 59 / 60 / 61 min DBP cliff
    await page.getByRole("button", { name: "Doğrudan satış (≥30 MW)" }).click();
    await expect(dbpStatus).toContainText("DBP son bildirim: 11:05");

    await page.getByRole("button", { name: "59 dk", exact: true }).click();
    await expect(dbpStatus).toHaveAttribute("data-tone", "within");
    await page.getByRole("button", { name: "60 dk", exact: true }).click();
    await expect(dbpStatus).toHaveAttribute("data-tone", "boundary");
    await page.getByRole("button", { name: "61 dk", exact: true }).click();
    await expect(dbpStatus).toHaveAttribute("data-tone", "late");
    await expect(page.getByTestId("notice-clock")).toHaveText("11:06");

    // Discrete fine steppers (-1 dk returns 61 -> 60 -> 59)
    const decreaseDelay = page.getByRole("button", {
        name: "Bildirim gecikmesi (DBP 1 saat sınırı): 1 dakika azalt",
    });
    await decreaseDelay.click();
    await expect(dbpStatus).toHaveAttribute("data-tone", "boundary");
    await decreaseDelay.click();
    await expect(dbpStatus).toHaveAttribute("data-tone", "within");

    // One-tap handoff copy + live status confirmation
    await page.getByRole("button", { name: "Mesajı kopyala" }).click();
    const copyStatus = page.getByRole("status", { name: "Kopyalama durumu" });
    await expect(copyStatus).toHaveText("Mesaj kopyalandı.");
    const copiedText = await page.evaluate(() =>
        (
            navigator.clipboard as unknown as { readCopied: () => string }
        ).readCopied(),
    );
    expect(copiedText).toContain("40 MW");
    expect(copiedText).toContain("10:05");
    expect(copiedText).toContain("14:05");
    expect(copiedText).toContain("kamuya açıklanmadan işlem");

    // Turn all stations back on -> 0 MW empty state disables copy button
    for (const name of ["Köşk 1", "Köşk 2", "Köşk 3", "Köşk 4"]) {
        await page.getByRole("button", { name: new RegExp(name) }).click();
    }
    await expect(page.getByTestId("lost-mw")).toHaveText("0 MW");
    await expect(dbpStatus).toHaveAttribute("data-tone", "none");
    await expect(dbpStatus).toContainText("Arıza yok");
    await expect(
        page.getByRole("button", { name: "Mesajı kopyala" }),
    ).toBeDisabled();

    // Re-trip Köşk 1 and verify clipboard denial fallback
    await page.getByRole("button", { name: /Köşk 1/ }).click();
    await page.evaluate(() => {
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: () => Promise.reject(new Error("denied")),
            },
        });
    });
    await page.getByRole("button", { name: "Mesajı kopyala" }).click();
    await expect(copyStatus).toHaveText(
        "Kopyalanamadı. Metni seçip kopyalayın.",
    );
    const manual = page.getByRole("textbox", {
        name: "Kopyalanacak arıza mesajı",
    });
    await expect(manual).toBeVisible();
    await expect(manual).toHaveValue(/10 MW/);

    // Verify zero CSP violations and zero axe violations at 1440x900
    cspViolations.push(
        ...(await page.evaluate(
            () => (window as unknown as { __csp: string[] }).__csp,
        )),
    );
    expect(cspViolations).toEqual([]);
    expect(await accessibilityViolations(page)).toEqual([]);

    const desktopOverflow = await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
    );
    expect(desktopOverflow).toBe(true);

    // SVG MW unit header sits clearly above the 40 tick without touching or clipping top bound
    const desktopMwGap = await page.evaluate(() => {
        const svg = document.querySelector("#ariza-etkisi svg");
        if (!svg) return null;
        const svgBox = svg.getBoundingClientRect();
        const texts = [...svg.querySelectorAll("text")];
        const unit = texts.find((el) => el.textContent?.trim() === "MW");
        const topTick = texts.find((el) => el.textContent?.trim() === "40");
        if (!unit || !topTick) return null;
        const uBox = unit.getBoundingClientRect();
        const tBox = topTick.getBoundingClientRect();
        return {
            topMargin: uBox.top - svgBox.top,
            gap: tBox.top - uBox.bottom,
        };
    });
    expect(desktopMwGap).not.toBeNull();
    expect(desktopMwGap!.topMargin).toBeGreaterThanOrEqual(0);
    expect(desktopMwGap!.gap).toBeGreaterThanOrEqual(2);

    // Desktop breakpoints (1024, 1120, 1216, 1440) preserve 2-column layout, KPI columns, and zero overflow
    for (const width of [1024, 1120, 1216, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await expect(page.getByTestId("mobile-live-summary")).toBeHidden();
        const desktopLayout = await page.evaluate(() => {
            const kosk4 = [
                ...document.querySelectorAll("#ariza-etkisi button"),
            ].find((el) => el.textContent?.includes("Köşk 4"));
            const faultStart = document.getElementById("fault-start");
            const delayPresets = document.querySelector(
                '[aria-label="Hızlı DBP gecikme eşikleri"]',
            );
            const figure = document.querySelector("#ariza-etkisi figure");
            const dbp = document.querySelector('[data-testid="dbp-verdict"]');
            const kpiGrid = document.querySelector(
                '[aria-label="Anlık kapasite özeti"]',
            );
            const gateBox = document.querySelector(
                '[aria-label="Saatlik piyasa kapıları"]',
            );
            const handoff = document.querySelector(
                '[data-testid="handoff-preview"]',
            )?.parentElement;
            if (
                !kosk4 ||
                !faultStart ||
                !delayPresets ||
                !figure ||
                !dbp ||
                !kpiGrid ||
                !gateBox ||
                !handoff
            ) {
                return null;
            }
            const k = kosk4.getBoundingClientRect();
            const f = faultStart.getBoundingClientRect();
            const p = delayPresets.getBoundingClientRect();
            const outputs = [figure, dbp, kpiGrid, gateBox].map((el) =>
                el.getBoundingClientRect(),
            );
            const minOutputLeft = Math.min(...outputs.map((r) => r.left));
            const maxOutputBottom = Math.max(...outputs.map((r) => r.bottom));
            const h = handoff.getBoundingClientRect();
            const kpiColumns = new Set(
                [...kpiGrid.children].map((c) =>
                    Math.round(c.getBoundingClientRect().left),
                ),
            ).size;
            return {
                noOverflow:
                    document.documentElement.scrollWidth <= window.innerWidth,
                controlsLeftOfOutputs:
                    k.right < minOutputLeft && f.right < minOutputLeft,
                slidersBelowBreakers:
                    f.top > k.bottom && f.top - k.bottom < 140,
                handoffBelowAll: h.top > Math.max(p.bottom, maxOutputBottom),
                kpiColumns,
            };
        });
        expect(desktopLayout, `desktop ${width}px`).toEqual({
            noOverflow: true,
            controlsLeftOfOutputs: true,
            slidersBelowBreakers: true,
            handoffBelowAll: true,
            kpiColumns: width >= 1216 ? 4 : 2,
        });
    }
});

test.describe("mobile 390x844 ergonomics and real touch arbitration", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("has zero overflow, 48px targets, zero control overlap, real touch scroll vs drag, reduced-motion and zero axe issues", async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto(outageRipplePath);
        await expect(
            page.getByRole("button", { name: "Toplayıcı altında" }),
        ).toBeEnabled();
        await expect(page.getByTestId("lost-mw")).toHaveText("10 MW");

        const overflow = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(overflow).toBe(true);

        // Mobile 390x844 places timing controls immediately below Köşk 1-4 and all outputs above handoffCard
        const mobileOrder = await page.evaluate(() => {
            const kosk4 = [
                ...document.querySelectorAll("#ariza-etkisi button"),
            ].find((el) => el.textContent?.includes("Köşk 4"));
            const faultStart = document.getElementById("fault-start");
            const delayPresets = document.querySelector(
                '[aria-label="Hızlı DBP gecikme eşikleri"]',
            );
            const figure = document.querySelector("#ariza-etkisi figure");
            const dbp = document.querySelector('[data-testid="dbp-verdict"]');
            const kpiGrid = document.querySelector(
                '[aria-label="Anlık kapasite özeti"]',
            );
            const gateBox = document.querySelector(
                '[aria-label="Saatlik piyasa kapıları"]',
            );
            const handoff = document.querySelector(
                '[data-testid="handoff-preview"]',
            )?.parentElement;
            if (
                !kosk4 ||
                !faultStart ||
                !delayPresets ||
                !figure ||
                !dbp ||
                !kpiGrid ||
                !gateBox ||
                !handoff
            ) {
                return null;
            }
            const k = kosk4.getBoundingClientRect();
            const f = faultStart.getBoundingClientRect();
            const p = delayPresets.getBoundingClientRect();
            const outputs = [figure, dbp, kpiGrid, gateBox].map((el) =>
                el.getBoundingClientRect(),
            );
            const firstOutputTop = Math.min(...outputs.map((r) => r.top));
            const maxOutputBottom = Math.max(...outputs.map((r) => r.bottom));
            return {
                gapBelowKosk4: Math.round(f.top - k.bottom),
                slidersAboveOutputs: p.bottom < firstOutputTop,
                allOutputsAboveHandoff:
                    maxOutputBottom < handoff.getBoundingClientRect().top,
            };
        });
        expect(mobileOrder).not.toBeNull();
        expect(mobileOrder!.gapBelowKosk4).toBeGreaterThan(0);
        expect(mobileOrder!.gapBelowKosk4).toBeLessThan(120);
        expect(mobileOrder!.slidersAboveOutputs).toBe(true);
        expect(mobileOrder!.allOutputsAboveHandoff).toBe(true);

        // Real keyboard Tab and Shift+Tab traversal follows visual order and never sits under sticky liveStrip
        const firstControl = page.getByRole("button", {
            name: "Doğrudan satış (≥30 MW)",
        });
        await firstControl.focus();
        const tabStops: {
            docMidY: number;
            left: number;
            inControlPanel: boolean;
            top: number;
            bottom: number;
            stripBottom: number;
            innerHeight: number;
        }[] = [];
        const readActiveStop = () =>
            page.evaluate(() => {
                const stage = document.querySelector("#ariza-etkisi");
                const strip = document.querySelector(
                    '[data-testid="mobile-live-summary"]',
                );
                const active = document.activeElement as HTMLElement | null;
                if (!stage || !strip || !active || !stage.contains(active)) {
                    return null;
                }
                const r = active.getBoundingClientRect();
                const s = strip.getBoundingClientRect();
                return {
                    docMidY: (r.top + r.bottom) / 2 + scrollY,
                    left: r.left,
                    inControlPanel: !!active.closest('[class*="controlPanel"]'),
                    top: r.top,
                    bottom: r.bottom,
                    stripBottom: s.bottom,
                    innerHeight: window.innerHeight,
                };
            });

        for (let step = 0; step < 20; step++) {
            if (step > 0) {
                await page.keyboard.press("Tab");
            }
            const stop = await readActiveStop();
            expect(stop, `Tab stop ${step}`).not.toBeNull();
            expect(stop!.bottom, `Tab stop ${step} visible`).toBeGreaterThan(0);
            expect(stop!.top, `Tab stop ${step} in viewport`).toBeLessThan(
                stop!.innerHeight,
            );
            if (stop!.inControlPanel) {
                expect(
                    stop!.top,
                    `Tab stop ${step} clear of sticky strip`,
                ).toBeGreaterThanOrEqual(stop!.stripBottom);
            }
            if (tabStops.length > 0) {
                const prev = tabStops[tabStops.length - 1]!;
                expect(stop!.docMidY).toBeGreaterThanOrEqual(prev.docMidY - 6);
                if (Math.abs(stop!.docMidY - prev.docMidY) <= 6) {
                    expect(stop!.left).toBeGreaterThanOrEqual(prev.left - 2);
                }
            }
            tabStops.push(stop!);
        }
        await expect(
            page.getByRole("button", { name: "Mesajı kopyala" }),
        ).toBeFocused();

        await page.keyboard.press("Shift+Tab");
        await expect(
            page.getByRole("button", { name: "61 dk", exact: true }),
        ).toBeFocused();
        const reverseStop = await readActiveStop();
        expect(reverseStop!.top).toBeGreaterThanOrEqual(
            reverseStop!.stripBottom,
        );

        // Every simulator button meets >= 48px hit-target height
        const minButtonHeight = await page.evaluate(() => {
            const stage = document.querySelector("#ariza-etkisi");
            if (!stage) return 0;
            const buttons = [...stage.querySelectorAll("button")];
            return Math.min(
                ...buttons.map((b) => b.getBoundingClientRect().height),
            );
        });
        expect(minButtonHeight).toBeGreaterThanOrEqual(48);

        // No overlapping breaker tiles, gate strip cells, or scrubber buttons vs range inputs
        const hasOverlap = await page.evaluate(() => {
            const overlaps = (elements: Element[]) => {
                const rects = elements.map((el) => el.getBoundingClientRect());
                for (let i = 0; i < rects.length; i++) {
                    for (let j = i + 1; j < rects.length; j++) {
                        const a = rects[i]!;
                        const b = rects[j]!;
                        const xOverlap =
                            Math.min(a.right, b.right) -
                            Math.max(a.left, b.left);
                        const yOverlap =
                            Math.min(a.bottom, b.bottom) -
                            Math.max(a.top, b.top);
                        if (xOverlap > 1 && yOverlap > 1) return true;
                    }
                }
                return false;
            };
            const scrubberOverlap = [
                ...document.querySelectorAll("#ariza-etkisi input[type=range]"),
            ].some((range) => {
                const row = range.parentElement?.parentElement;
                if (!row) return false;
                return overlaps([range, ...row.querySelectorAll("button")]);
            });
            return (
                overlaps([
                    ...document.querySelectorAll(
                        "#ariza-etkisi [data-tripped]",
                    ),
                ]) ||
                overlaps([
                    ...document.querySelectorAll(
                        '[data-testid="gate-strip"] > li',
                    ),
                ]) ||
                scrubberOverlap
            );
        });
        expect(hasOverlap).toBe(false);

        // Real CDP touch arbitration on DragRange v2
        const delaySlider = page.getByRole("slider", {
            name: "Bildirim gecikmesi (DBP 1 saat sınırı)",
        });
        const cdp = await page.context().newCDPSession(page);
        const waitForScrollIdle = () =>
            page.evaluate(
                () =>
                    new Promise<void>((resolve) => {
                        let last = scrollY;
                        let stable = 0;
                        const tick = () => {
                            if (scrollY === last) {
                                stable += 1;
                                if (stable >= 3) {
                                    resolve();
                                    return;
                                }
                            } else {
                                last = scrollY;
                                stable = 0;
                            }
                            requestAnimationFrame(tick);
                        };
                        requestAnimationFrame(tick);
                    }),
            );
        async function swipe(at: number, dx: number, dy: number) {
            await waitForScrollIdle();
            await delaySlider.evaluate((element) =>
                element.scrollIntoView({
                    block: "center",
                    behavior: "instant",
                }),
            );
            await page.evaluate(
                () =>
                    new Promise<void>((resolve) =>
                        requestAnimationFrame(() =>
                            requestAnimationFrame(() => resolve()),
                        ),
                    ),
            );
            const box = (await delaySlider.boundingBox())!;
            const x = box.x + box.width * at;
            const y = box.y + box.height / 2;
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchStart",
                touchPoints: [{ x, y }],
            });
            for (let step = 1; (dx || dy) && step <= 8; step++) {
                await cdp.send("Input.dispatchTouchEvent", {
                    type: "touchMove",
                    touchPoints: [
                        { x: x + (dx * step) / 8, y: y + (dy * step) / 8 },
                    ],
                });
                await page.evaluate(
                    () =>
                        new Promise<void>((resolve) =>
                            requestAnimationFrame(() => resolve()),
                        ),
                );
            }
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchEnd",
                touchPoints: [],
            });
        }

        const beforeScroll = await page.evaluate(() => scrollY);
        await swipe(0.5, 3, -180);
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(beforeScroll);
        await expect(delaySlider).toHaveValue("15");

        // Diagonal swipe dominated by vertical motion scrolls without mutating slider
        await delaySlider.evaluate((element) =>
            element.scrollIntoView({ block: "center", behavior: "instant" }),
        );
        const beforeDiag = await page.evaluate(() => scrollY);
        await swipe(0.5, 18, -160);
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(beforeDiag);
        await expect(delaySlider).toHaveValue("15");

        // Horizontal swipe updates slider cleanly
        await swipe(0.25, 100, 2);
        await expect(delaySlider).not.toHaveValue("15");

        // Keyboard ArrowRight steps cleanly by +1 min
        const afterSwipe = Number(await delaySlider.inputValue());
        await delaySlider.focus();
        await page.keyboard.press("ArrowRight");
        await expect(delaySlider).toHaveValue(String(afterSwipe + 1));

        // While scrubbing sliders on mobile 390x844, sticky live summary + adjacent chart stay visible in viewport
        const inViewportFeedback = await page.evaluate(() => {
            const strip = document.querySelector(
                '[data-testid="mobile-live-summary"]',
            );
            const svg = document.querySelector("#ariza-etkisi svg");
            if (!strip || !svg) return null;
            const stripBox = strip.getBoundingClientRect();
            const svgBox = svg.getBoundingClientRect();
            return {
                stripVisible:
                    stripBox.top >= 0 &&
                    stripBox.bottom <= window.innerHeight &&
                    stripBox.height >= 32,
                stripText: strip.textContent ?? "",
                chartVisibleBelowSliders:
                    svgBox.top < window.innerHeight && svgBox.bottom > 0,
            };
        });
        expect(inViewportFeedback).not.toBeNull();
        expect(inViewportFeedback!.stripVisible).toBe(true);
        expect(inViewportFeedback!.stripText).toContain("−10 MW");
        expect(inViewportFeedback!.stripText).toContain("kayıp");
        expect(inViewportFeedback!.stripText).toContain(
            "Eşik altı · DBP 11:05",
        );
        expect(inViewportFeedback!.chartVisibleBelowSliders).toBe(true);

        // Genuine live transitions on mobile summary strip across delay cliff, MW threshold, start time, and 0-fault stability
        const liveStrip = page.getByTestId("mobile-live-summary");
        await page.getByRole("button", { name: "59 dk", exact: true }).click();
        await expect(liveStrip).toHaveAttribute("data-tone", "within");
        await expect(liveStrip).toContainText(
            "Eşik altı · DBP 11:05 · 1 dk kaldı",
        );

        await page.getByRole("button", { name: "60 dk", exact: true }).click();
        await expect(liveStrip).toHaveAttribute("data-tone", "boundary");
        await expect(liveStrip).toContainText(
            "Eşik altı · DBP 11:05 · tam sınırda",
        );

        await page.getByRole("button", { name: "61 dk", exact: true }).click();
        await expect(liveStrip).toHaveAttribute("data-tone", "late");
        await expect(liveStrip).toContainText(
            "Eşik altı · DBP 11:05 · 1 dk geçti",
        );

        await page.getByRole("button", { name: /Köşk 2/ }).click();
        await expect(liveStrip).toContainText("−20 MW");
        await expect(liveStrip).toContainText(
            "Eşik altı · DBP 11:05 · 1 dk geçti",
        );

        await page.getByRole("button", { name: /Köşk 3/ }).click();
        await expect(liveStrip).toContainText("−30 MW");
        await expect(liveStrip).toContainText("DBP sınırı 11:05 · 1 dk geçti");
        await expect(liveStrip).not.toContainText("Eşik altı");

        const faultStartSlider = page.getByRole("slider", {
            name: "Arıza başlangıcı",
        });
        await faultStartSlider.focus();
        await page.keyboard.press("ArrowRight");
        await expect(liveStrip).toContainText("DBP sınırı 11:10 · 1 dk geçti");

        const faultedHeight = (await liveStrip.boundingBox())!.height;
        for (const name of ["Köşk 1", "Köşk 2", "Köşk 3"]) {
            await page.getByRole("button", { name: new RegExp(name) }).click();
        }
        await expect(liveStrip).toContainText("0 MW · Arıza yok");
        await expect(liveStrip).toContainText("40 MW emre amade");
        const emptyHeight = (await liveStrip.boundingBox())!.height;
        expect(Math.abs(faultedHeight - emptyHeight)).toBeLessThanOrEqual(2);

        await page.getByRole("button", { name: /Köşk 1/ }).click();

        // Zero axe violations at 390x844 and MW unit header keeps clean gap above 40 tick
        const mobileMwGap = await page.evaluate(() => {
            const svg = document.querySelector("#ariza-etkisi svg");
            if (!svg) return null;
            const svgBox = svg.getBoundingClientRect();
            const texts = [...svg.querySelectorAll("text")];
            const unit = texts.find((el) => el.textContent?.trim() === "MW");
            const topTick = texts.find((el) => el.textContent?.trim() === "40");
            if (!unit || !topTick) return null;
            const uBox = unit.getBoundingClientRect();
            const tBox = topTick.getBoundingClientRect();
            return {
                topMargin: uBox.top - svgBox.top,
                gap: tBox.top - uBox.bottom,
            };
        });
        expect(mobileMwGap).not.toBeNull();
        expect(mobileMwGap!.topMargin).toBeGreaterThanOrEqual(0);
        expect(mobileMwGap!.gap).toBeGreaterThanOrEqual(1);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test("keeps keyboard focus clear of wrapped sticky liveStrip and zero overflow at 24px root font size and 320px width", async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto(outageRipplePath);
        await expect(
            page.getByRole("button", { name: "Toplayıcı altında" }),
        ).toBeEnabled();

        // Enlarge root font size to 24px (simulating 150% browser font setting)
        await page.evaluate(() => {
            document.documentElement.style.fontSize = "24px";
        });

        const noOverflow390 = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(noOverflow390).toBe(true);

        // Reproduction of WCAG 2.4.11 blocker: 23:55 start (multi-line next-day deadline) + 61 dk -> Shift+Tab back to #fault-start
        const faultStart = page.getByRole("slider", {
            name: "Arıza başlangıcı",
        });
        await faultStart.focus();
        await page.keyboard.press("End");
        await expect(faultStart).toHaveValue("1435");

        const preset61 = page.getByRole("button", {
            name: "61 dk",
            exact: true,
        });
        await preset61.click();
        await preset61.focus();
        await expect(page.getByTestId("mobile-live-summary")).toContainText(
            "00:55 (ertesi gün)",
        );

        const shiftTabUntilFaultStart = async () => {
            for (let step = 1; step <= 15; step++) {
                await page.keyboard.press("Shift+Tab");
                const clearance = await page.evaluate(() => {
                    const strip = document.querySelector(
                        '[data-testid="mobile-live-summary"]',
                    );
                    const active = document.activeElement as HTMLElement | null;
                    if (!strip || !active) return null;
                    const s = strip.getBoundingClientRect();
                    const a = active.getBoundingClientRect();
                    return {
                        id: active.id,
                        stripBottom: s.bottom,
                        activeTop: a.top,
                        activeBottom: a.bottom,
                        innerHeight: window.innerHeight,
                    };
                });
                expect(clearance, `Shift+Tab step ${step}`).not.toBeNull();
                expect(
                    clearance!.activeTop,
                    `Shift+Tab step ${step} (${clearance!.id}) clear of wrapped strip`,
                ).toBeGreaterThanOrEqual(clearance!.stripBottom);
                expect(clearance!.activeBottom).toBeLessThanOrEqual(
                    clearance!.innerHeight,
                );
                if (clearance!.id === "fault-start") {
                    return step;
                }
            }
            return -1;
        };

        expect(await shiftTabUntilFaultStart()).toBeGreaterThan(0);
        await expect(faultStart).toBeFocused();

        // Narrow 320px width also keeps zero horizontal overflow and clean focus clearance
        await page.setViewportSize({ width: 320, height: 844 });
        const noOverflow320 = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(noOverflow320).toBe(true);

        await preset61.focus();
        expect(await shiftTabUntilFaultStart()).toBeGreaterThan(0);
        await expect(faultStart).toBeFocused();
    });
});
