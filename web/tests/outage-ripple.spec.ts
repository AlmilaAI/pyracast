import { accessibilityViolations } from "./support/accessibility";
import { expect, test } from "./support/test";
import budget from "../bundle-budget.json";
import { gzipBytes } from "../testing/bundle-budget";
import {
    DEFAULT_INPUT,
    MW_PROBLEMS,
    TIME_PROBLEM,
    evaluateOutage,
    outageRules,
    parseClock,
    readLossMw,
} from "../src/features/public-site/instruments/outage-ripple/model";
import { clock } from "../src/features/public-site/instruments/gates";
import {
    outageRippleDescription,
    outageRipplePath,
    outageRippleTitle,
    outageRippleUpdated,
} from "../src/lib/outage-ripple-metadata";
import { readBundle } from "../src/lib/content/store";

const bundleRules = readBundle().ruleData.rules;
const rules2026 = outageRules(bundleRules, "2026-12-30")!;
const rules2027 = outageRules(bundleRules, "2027-01-01")!;

test("outage model computes exact gate limits, boundaries, DBP 2027 switch, and tomorrow lines", () => {
    // Default: aggregator, 10 MW, 10:05–14:05, Örnek, before 1 Jan 2027
    const base = evaluateOutage(DEFAULT_INPUT, rules2026);
    expect(base.returnNextDay).toBe(false);
    expect(base.durationMin).toBe(240);
    expect(base.dbpInForce).toBe(false);
    expect(base.dbpDeadlineText).toBe("11:05");
    expect(base.headline).toBe("Toplayıcınıza hemen bildirin.");
    expect(base.dbpLine).toContain(
        "Portföydeki kayıp 50 MW'a ulaşırsa veya olay fiyatı etkileyebilecekse toplayıcı DBP'de açıklar, son 11:05.",
    );
    expect(base.dbpLine).toContain("1 Ocak 2027'de başlar");
    expect(base.saleLine).toBe(
        "Satışı düzeltilebilen ilk saat 12:00–13:00, son 11:00.",
    );
    expect(base.tomorrowLine).toBeNull();
    expect(base.closedHours.map((h) => h.hour)).toEqual([10]);
    expect(base.planOnlyHours.map((h) => h.hour)).toEqual([11]);
    expect(base.saleAndPlanHours.map((h) => h.hour)).toEqual([12, 13, 14]);
    expect(base.messageText.startsWith("ÖRNEK\nArıza bildirimi\n")).toBe(true);
    expect(base.messageText).toContain("Kayıp güç: 10 MW");
    expect(base.messageText).toContain("Başlangıç: 30 Aralık 2026 10:05");
    expect(base.messageText).toContain("Beklenen dönüş: 30 Aralık 2026 14:05");
    expect(base.messageText).toContain(
        "Satış düzeltmesi açık: 12:00–13:00 (son 11:00), 13:00–14:00 (son 12:00), 14:00–15:00 (son 13:00)",
    );
    expect(base.messageText).toContain(
        "Yalnız plan açık: 11:00–12:00 (son 10:30)",
    );
    expect(base.messageText).toContain("Kapandı: 10:00–11:00");
    expect(base.messageText).toContain("DBP: gerekiyorsa son 11:05");

    // On 1 January 2027: DBP is in force, nothing about a start date anywhere
    const inForce = evaluateOutage(
        { ...DEFAULT_INPUT, isExample: false },
        rules2027,
    );
    expect(inForce.dbpInForce).toBe(true);
    expect(inForce.dbpLine).not.toContain("1 Ocak 2027");
    expect(inForce.dbpLine).not.toContain("başlar");
    expect(inForce.messageText.startsWith("Arıza bildirimi\n")).toBe(true);
    expect(inForce.messageText).toContain("DBP: gerekiyorsa son 11:05\n");
    expect(inForce.messageText).not.toContain("başlar");

    // Exact boundary: closed when start >= limit (hour 12: sale 11:00, plan 11:30)
    const hour12At = (startMin: number) =>
        evaluateOutage(
            {
                ...DEFAULT_INPUT,
                startMin,
                returnClockMin: 14 * 60,
                isExample: false,
            },
            rules2027,
        ).hours.find((h) => h.hour === 12)!;
    expect(hour12At(10 * 60 + 59).state).toBe("sale_and_plan");
    expect(hour12At(11 * 60).state).toBe("plan_only");
    expect(hour12At(11 * 60 + 29).state).toBe("plan_only");
    expect(hour12At(11 * 60 + 30).state).toBe("closed");

    // Aggregator >= 30 MW vs own sale >= 30 MW and < 30 MW
    const agg30 = evaluateOutage(
        { ...DEFAULT_INPUT, lostMw: 30, isExample: false },
        rules2027,
    );
    expect(agg30.meetsPlantThreshold).toBe(true);
    expect(agg30.dbpLine).toBe("DBP açıklamasını toplayıcı yapar, son 11:05.");
    expect(agg30.ownNotes).toEqual([]);

    const own30 = evaluateOutage(
        { ...DEFAULT_INPUT, seller: "own", lostMw: 30, isExample: false },
        rules2027,
    );
    expect(own30.headline).toBe("DBP'ye girin, son 11:05.");
    expect(own30.dbpLine).toBe(
        "Kayıp MW, başlangıç, beklenen dönüş ve neden. Gece ve tatilde de geçerli.",
    );
    expect(own30.ownNotes).toEqual([
        "Açıklamadan önce işlem yapmayın; geri alım muafiyeti için dayanağa bakın.",
        "İletime bağlıysanız zorunlu kaybı TEİAŞ'a da bildirin.",
    ]);
    expect(own30.messageText.startsWith("Arıza bilgisi\n")).toBe(true);
    expect(own30.messageText).toContain("DBP girişi: son 11:05");

    const ownSub = evaluateOutage(
        { ...DEFAULT_INPUT, seller: "own", lostMw: 29.9, isExample: false },
        rules2027,
    );
    expect(ownSub.headline).toBe("DBP eşiğinin altında.");
    expect(ownSub.dbpLine).toBe(
        "Olay fiyatı önemli ölçüde etkileyebilecekse yine açıklayın, son 11:05.",
    );
    expect(ownSub.ownNotes[0]).toBe(
        "Açıklama gerekiyorsa önce açıklayın, sonra işlem yapın.",
    );
    expect(ownSub.messageText).toContain("DBP girişi: gerekiyorsa son 11:05");

    // Return at or before start -> next day (max 24 h) and all 4 tomorrow-line regimes
    const exact24h = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 10 * 60 + 5,
            returnClockMin: 10 * 60 + 5,
            isExample: false,
        },
        rules2027,
    );
    expect(exact24h.returnNextDay).toBe(true);
    expect(exact24h.durationMin).toBe(24 * 60);
    expect(exact24h.tomorrowLine).toContain("son 12:30");
    expect(exact24h.tomorrowLine).toContain("son 15:30");
    expect(exact24h.messageText).toContain("Beklenen dönüş: 2 Ocak 2027 10:05");

    const afterOffers = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 13 * 60,
            returnClockMin: 9 * 60,
            isExample: false,
        },
        rules2027,
    );
    expect(afterOffers.tomorrowLine).toContain("yarının teklifi kapandı");
    expect(afterOffers.tomorrowLine).toContain("son 15:30");
    expect(afterOffers.tomorrowLine).toContain("18:00");

    const afterPlan = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 16 * 60,
            returnClockMin: 9 * 60,
            isExample: false,
        },
        rules2027,
    );
    expect(afterPlan.tomorrowLine).toContain(
        "yarının teklifi ve ilk planı kapandı",
    );
    expect(afterPlan.tomorrowLine).toContain("18:00");

    const afterIntradayOpen = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 19 * 60,
            returnClockMin: 9 * 60,
            isExample: false,
        },
        rules2027,
    );
    expect(afterIntradayOpen.tomorrowLine).toContain("GİP'te");
    expect(afterIntradayOpen.tomorrowLine).toContain("KGÜP'te");

    // Back before tomorrow's sun: nothing of tomorrow's plan changes.
    const overnight = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 14 * 60,
            returnClockMin: 3 * 60,
            isExample: false,
        },
        rules2027,
    );
    expect(overnight.returnNextDay).toBe(true);
    expect(overnight.tomorrowLine).toBeNull();

    // Past-midnight DBP deadline and fault without sun
    const night = evaluateOutage(
        {
            seller: "own",
            lostMw: 35,
            startMin: 23 * 60 + 30,
            returnClockMin: 23 * 60 + 55,
            isExample: false,
        },
        rules2027,
    );
    expect(night.dbpDeadlineNextDay).toBe(true);
    expect(night.dbpDeadlineText).toBe("00:30 (ertesi gün)");
    expect(night.headline).toBe("DBP'ye girin, son 00:30 (ertesi gün).");
    expect(night.hasAnySun).toBe(false);
    expect(night.saleLine).toBe(
        "Bu saatlerde güneş yok; satış ve plan değişmez.",
    );

    // Late sunny hour with no sale-open hour remaining today
    const lateSun = evaluateOutage(
        {
            ...DEFAULT_INPUT,
            startMin: 16 * 60 + 30,
            returnClockMin: 17 * 60 + 30,
            isExample: false,
        },
        rules2027,
    );
    expect(lateSun.hasTodaySun).toBe(true);
    expect(lateSun.firstSaleOpen).toBeNull();
    expect(lateSun.saleLine).toBe(
        "Bugün satışı düzeltilebilecek saat kalmadı.",
    );

    // Rule-book gate overrides flow directly into deadlines and tomorrow line
    const custom = outageRules(
        {
            ...bundleRules,
            "plan.intradayGateBeforeDelivery": [
                {
                    ...bundleRules["plan.intradayGateBeforeDelivery"]![0],
                    validFrom: "2027-01-01",
                    value: 90,
                },
                ...bundleRules["plan.intradayGateBeforeDelivery"]!,
            ],
            "market.dayAheadOfferClose": [
                {
                    ...bundleRules["market.dayAheadOfferClose"]![0],
                    validFrom: "2027-01-01",
                    value: 14 * 60 + 15,
                },
                ...bundleRules["market.dayAheadOfferClose"]!,
            ],
        },
        "2027-01-01",
    )!;
    const customEval = evaluateOutage(
        { ...DEFAULT_INPUT, returnClockMin: 9 * 60, isExample: false },
        custom,
    );
    expect(
        clock(customEval.hours.find((h) => h.hour === 12)!.saleLimitMin),
    ).toBe("10:30");
    expect(customEval.assumptionLine).toContain("GİP teslimden 90 dk");
    expect(customEval.tomorrowLine).toContain("son 14:15");
});

test("MW parser validates decimal comma/point, bounds, and unclear thousands dot", () => {
    expect(readLossMw("10")).toEqual({ value: 10 });
    expect(readLossMw("12,5")).toEqual({ value: 12.5 });
    expect(readLossMw("12.5")).toEqual({ value: 12.5 });
    expect(readLossMw("5000")).toEqual({ value: 5000 });
    expect(readLossMw("")).toEqual({ problem: "missing" });
    expect(readLossMw("abc")).toEqual({ problem: "notANumber" });
    expect(readLossMw("2.500")).toEqual({ problem: "dotUnclear" });
    expect(readLossMw("0")).toEqual({ problem: "nonPositive" });
    expect(readLossMw("-5")).toEqual({ problem: "nonPositive" });
    expect(readLossMw("5000,1")).toEqual({ problem: "tooLarge" });
    expect(MW_PROBLEMS.dotUnclear).toContain("virgülle");
});

test("24h clock parser accepts colon, dot, compact digits, and single hour; rejects invalid times", () => {
    expect(parseClock("10:05")).toBe(10 * 60 + 5);
    expect(parseClock("10.05")).toBe(10 * 60 + 5);
    expect(parseClock("1005")).toBe(10 * 60 + 5);
    expect(parseClock("905")).toBe(9 * 60 + 5);
    expect(parseClock("9")).toBe(9 * 60);
    expect(parseClock("09")).toBe(9 * 60);
    expect(parseClock("0")).toBe(0);
    expect(parseClock("9:05")).toBe(9 * 60 + 5);
    expect(parseClock("9.05")).toBe(9 * 60 + 5);
    expect(parseClock("2359")).toBe(23 * 60 + 59);
    expect(parseClock(" 14.30 ")).toBe(14 * 60 + 30);

    expect(parseClock("")).toBeNull();
    expect(parseClock("   ")).toBeNull();
    expect(parseClock("abc")).toBeNull();
    expect(parseClock("24")).toBeNull();
    expect(parseClock("24:00")).toBeNull();
    expect(parseClock("10:60")).toBeNull();
    expect(parseClock("1060")).toBeNull();
    expect(parseClock("960")).toBeNull();
    expect(parseClock("10:5")).toBeNull();
    expect(parseClock("10:05 AM")).toBeNull();
    expect(parseClock("12345")).toBeNull();
    expect(parseClock("-9")).toBeNull();
});

test("outage route has valid redirects, sitemap, metadata, and SSR parity without JS", async ({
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
        await expect(page.locator("main h1")).toHaveText(
            "Arıza oldu. Kime, kaça kadar?",
        );
        await expect(page.locator("main header")).not.toContainText(
            "GİP H−60 · KGÜP H−30 · DBP 1 saat",
        );

        await expect(
            page.getByRole("status", { name: "Bildirim kararı" }),
        ).toHaveText("Toplayıcınıza hemen bildirin.");
        await expect(page.locator("#yanit")).toContainText(
            "Satışı düzeltilebilen ilk saat 12:00–13:00, son 11:00.",
        );
        await expect(page.locator("#ariza-etkisi")).toContainText(
            "GİP teslimden 60 dk, KGÜP 30 dk önce kapanır.",
        );
        await expect(
            page.locator(
                '#ariza-etkisi a[href="/tr/rehber/enerji-dengesizligi/"]',
            ),
        ).toHaveText("Düzeltilmeyen saat kaça mal olur? →");

        // Accessible table exists in SSR without JS
        const table = page.locator("#ariza-etkisi table");
        await expect(table).toContainText("12:00–13:00");
        await expect(table).toContainText("11:00");

        // Dayanak details and related rows exist
        await expect(
            page.locator("#dbp-ve-kapilar details summary"),
        ).toHaveText("Dayanak");
        await expect(
            page.locator(
                '#ilgili-rehberler a[href="/tr/rehber/enerji-dengesizligi/"]',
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

test("interactive desktop flow: inputs, seller choice, validation, drag handles, message copy and fallback", async ({
    page,
}) => {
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

    const mwInput = page.getByLabel("Kayıp");
    const startInput = page.getByLabel("Başladı");
    const returnInput = page.getByLabel("Dönecek");
    const headline = page.getByRole("status", { name: "Bildirim kararı" });

    // Initial default state: Örnek, desktop message details open by default (preview only)
    await expect(page.locator("#ariza-etkisi")).toContainText("Örnek");
    await expect(headline).toHaveText("Toplayıcınıza hemen bildirin.");
    const messageDetails = page.locator("#ariza-etkisi details");
    await expect(messageDetails).toHaveAttribute("open", "");
    await expect(messageDetails.locator("pre")).toContainText("ÖRNEK");
    await expect(messageDetails.locator("button")).toHaveCount(0);

    // Action button lives inside #yanit right under the sale line, rectangular (not pill)
    const copyButton = page
        .locator("#yanit")
        .getByRole("button", { name: "Mesajı kopyala" });
    await expect(copyButton).toBeVisible();
    const buttonRadius = await copyButton.evaluate((el) =>
        parseFloat(getComputedStyle(el).borderTopLeftRadius),
    );
    expect(buttonRadius).toBeLessThanOrEqual(8);

    // Normal figures in headline and running answer text; tabular in inputs
    const figureStyles = await page.evaluate(() => ({
        headline: getComputedStyle(document.querySelector("#yanit output")!)
            .fontVariantNumeric,
        saleLine: getComputedStyle(document.querySelector("#yanit p")!)
            .fontVariantNumeric,
        startInput: getComputedStyle(
            document.querySelector('input[name="startTime"]')!,
        ).fontVariantNumeric,
    }));
    expect(figureStyles.headline).not.toContain("tabular-nums");
    expect(figureStyles.saleLine).not.toContain("tabular-nums");
    expect(figureStyles.startInput).toContain("tabular-nums");

    // Full-width drawing aligns flush with Hazır mesaj fold (no 48px left indent)
    const sceneAlignment = await page.evaluate(() => {
        const fold = document
            .querySelector("#ariza-etkisi details")!
            .getBoundingClientRect();
        const columns = document
            .querySelector("#ariza-etkisi ol")!
            .getBoundingClientRect();
        return Math.abs(columns.left - fold.left);
    });
    expect(sceneAlignment).toBeLessThanOrEqual(2);
    await expect(page.locator("#ariza-etkisi")).toContainText(
        "Satış için son saat",
    );
    await expect(page.locator("#ariza-etkisi")).toContainText(
        "Plan için son saat",
    );

    // Time inputs are 24h text fields with inputMode="numeric", normalize on blur, arrow steps 5 min
    await expect(startInput).toHaveAttribute("type", "text");
    await expect(startInput).toHaveAttribute("inputmode", "numeric");
    await expect(returnInput).toHaveAttribute("type", "text");
    await expect(returnInput).toHaveAttribute("inputmode", "numeric");

    await startInput.fill("9");
    await startInput.blur();
    await expect(startInput).toHaveValue("09:00");

    await startInput.fill("905");
    await startInput.blur();
    await expect(startInput).toHaveValue("09:05");

    await startInput.fill("10.05");
    await startInput.blur();
    await expect(startInput).toHaveValue("10:05");

    await startInput.focus();
    await startInput.press("ArrowUp");
    await expect(startInput).toHaveValue("10:10");
    await startInput.press("ArrowDown");
    await expect(startInput).toHaveValue("10:05");

    // Invalid time shows problem text on blur and disables action button
    await startInput.fill("25:99");
    await startInput.blur();
    await expect(startInput).toHaveAttribute("aria-invalid", "true");
    await expect(page.locator("#ariza-etkisi")).toContainText(TIME_PROBLEM);
    await expect(copyButton).toBeDisabled();

    await startInput.fill("1005");
    await startInput.blur();
    await expect(startInput).toHaveAttribute("aria-invalid", "false");
    await expect(startInput).toHaveValue("10:05");

    // Validation: 0, >5000, unclear dot
    await mwInput.fill("0");
    await expect(mwInput).toHaveAttribute("aria-invalid", "true");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        MW_PROBLEMS.nonPositive,
    );
    await expect(copyButton).toBeDisabled();

    await mwInput.fill("2.500");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        MW_PROBLEMS.dotUnclear,
    );

    await mwInput.fill("5001");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        MW_PROBLEMS.tooLarge,
    );

    // Valid decimal comma >= 30 MW switches to Sizin hesabınız and drops ÖRNEK
    await mwInput.fill("35,5");
    await expect(mwInput).toHaveAttribute("aria-invalid", "false");
    await expect(page.locator("#ariza-etkisi")).toContainText(
        "Sizin hesabınız",
    );
    await expect(messageDetails.locator("pre")).not.toContainText("ÖRNEK");
    await expect(messageDetails.locator("pre")).toContainText("35,5 MW");

    // Switch seller to Kendimiz -> DBP line + own notes
    await page.getByRole("button", { name: "Kendimiz" }).click();
    await expect(headline).toHaveText("DBP'ye girin, son 11:05.");
    await expect(page.locator("#yanit")).toContainText("TEİAŞ'a da bildirin");
    await expect(messageDetails.locator("pre")).toContainText("Arıza bilgisi");
    await expect(messageDetails.locator("pre")).toContainText(
        "DBP girişi: son 11:05",
    );

    // Return at or before start -> next day + tomorrow line
    await returnInput.fill("09:00");
    await expect(page.locator("#ariza-etkisi")).toContainText("ertesi gün");
    await expect(page.locator("#yanit")).toContainText("Arıza yarına sarkıyor");

    // Night-only fault -> no sun message, DBP duty remains
    await startInput.fill("23:15");
    await returnInput.fill("23:45");
    await expect(headline).toHaveText("DBP'ye girin, son 00:15 (ertesi gün).");
    await expect(page.locator("#yanit")).toContainText(
        "Bu saatlerde güneş yok; satış ve plan değişmez.",
    );

    // Drag handles update times in 5-min steps
    await startInput.fill("10:05");
    await returnInput.fill("14:05");
    const startSlider = page.getByRole("slider", { name: "Arıza başlangıcı" });
    await startSlider.focus();
    await startSlider.press("ArrowRight");
    await expect(startInput).toHaveValue("10:10");

    // "Şimdi" button sets current Istanbul time
    await page.getByRole("button", { name: "Şimdi" }).click();
    await expect(startInput).toHaveValue(/^\d{2}:\d{2}$/);

    // Copy button + clipboard failure fallback
    await startInput.fill("10:05");
    await copyButton.click();
    const copyStatus = page.getByRole("status", { name: "Kopyalama durumu" });
    await expect(copyStatus).toHaveText("Mesaj kopyalandı.");
    const copiedText = await page.evaluate(() =>
        (
            navigator.clipboard as unknown as { readCopied: () => string }
        ).readCopied(),
    );
    expect(copiedText).toContain("35,5 MW");

    await page.evaluate(() => {
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: () => Promise.reject(new Error("denied")),
            },
        });
    });
    await copyButton.click();
    await expect(copyStatus).toHaveText(
        "Kopyalanamadı. Metni seçip kopyalayın.",
    );
    await expect(
        page.getByRole("textbox", { name: "Kopyalanacak arıza mesajı" }),
    ).toBeVisible();

    const csp = await page.evaluate(
        () => (window as unknown as { __csp: string[] }).__csp,
    );
    expect(csp).toEqual([]);
    expect(await accessibilityViolations(page)).toEqual([]);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
});

test.describe("phone 390x844 and 320px ergonomics, share button, and above-the-fold answer", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("answer, sale line, and send button visible above 844px fold; share falls back to copy; zero overflow at 390 and 320", async ({
        page,
    }) => {
        await page.addInitScript(() => {
            const shared: unknown[] = [];
            (window as unknown as { __shared: unknown[] }).__shared = shared;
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
            Object.defineProperty(navigator, "share", {
                configurable: true,
                value: (payload: unknown) => {
                    shared.push(payload);
                    return Promise.resolve();
                },
            });
            const realMatchMedia = window.matchMedia.bind(window);
            window.matchMedia = (query: string) => {
                if (query === "(pointer: coarse)") {
                    return {
                        ...realMatchMedia(query),
                        matches: true,
                        media: query,
                    };
                }
                return realMatchMedia(query);
            };
        });

        await page.goto(outageRipplePath);

        // Answer, sale line, and "Mesajı gönder" button all fit above the 844px fold without scrolling
        const headline = page.getByRole("status", { name: "Bildirim kararı" });
        const saleLine = page
            .locator("#yanit")
            .getByText(/Satışı düzeltilebilen ilk saat/);
        const sendBtn = page
            .locator("#yanit")
            .getByRole("button", { name: "Mesajı gönder" });
        await expect(headline).toBeVisible();
        await expect(saleLine).toBeVisible();
        await expect(sendBtn).toBeVisible();

        for (const [label, locator] of [
            ["headline", headline],
            ["saleLine", saleLine],
            ["sendBtn", sendBtn],
        ] as const) {
            const box = (await locator.boundingBox())!;
            expect(
                box.y + box.height,
                `${label} above 844px fold`,
            ).toBeLessThanOrEqual(844);
        }

        // Tapping "Mesajı gönder" invokes Web Share
        await sendBtn.click();
        const shared = await page.evaluate(
            () =>
                (window as unknown as { __shared: { text: string }[] })
                    .__shared,
        );
        expect(shared).toHaveLength(1);
        expect(shared[0]!.text).toContain("10 MW");

        // When Web Share fails (non-AbortError), it falls back to copying
        await page.evaluate(() => {
            Object.defineProperty(navigator, "share", {
                configurable: true,
                value: () => Promise.reject(new Error("share failed")),
            });
        });
        await sendBtn.click();
        await expect(
            page.getByRole("status", { name: "Kopyalama durumu" }),
        ).toHaveText("Mesaj kopyalandı.");
        const fallbackCopied = await page.evaluate(() =>
            (
                navigator.clipboard as unknown as { readCopied: () => string }
            ).readCopied(),
        );
        expect(fallbackCopied).toContain("10 MW");

        // On phone, message details starts closed and opens on tap showing preview only
        const details = page.locator("#ariza-etkisi details");
        await expect(details).not.toHaveAttribute("open", "");
        await details.locator("summary").click();
        await expect(details).toHaveAttribute("open", "");
        await expect(details.locator("pre")).toContainText("Arıza bildirimi");
        await expect(details.locator("button")).toHaveCount(0);

        // All interactive buttons inside the stage meet >= 44px height
        const minButtonHeight = await page.evaluate(() => {
            const buttons = [
                ...document.querySelectorAll("#ariza-etkisi button"),
            ];
            return Math.min(
                ...buttons.map((b) => b.getBoundingClientRect().height),
            );
        });
        expect(minButtonHeight).toBeGreaterThanOrEqual(44);

        // Zero overflow at 390 and 320, zero axe violations at 390
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        await page.setViewportSize({ width: 320, height: 844 });
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
    });
});
