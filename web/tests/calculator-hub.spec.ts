import { readFileSync } from "node:fs";
import path from "node:path";
import { gzipSync } from "node:zlib";
import { expect, test } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { readBundle } from "../src/lib/content/store";
import { plantDay, shiftDay } from "../src/lib/format/time";
import { clippingLabPath } from "../src/lib/clipping-lab-metadata";
import { forecastFilePath } from "../src/lib/forecast-file-metadata";
import {
    guidePath,
    instrumentSlugs,
    kupstPath,
} from "../src/lib/content/paths";
import {
    calculatorHubPath,
    guideListPath,
    marketPages,
} from "../src/lib/public-metadata";
import { computeKgupHubAnswer } from "../src/features/public-site/calculator-hub-kgup";
import {
    hubClippingAnswer,
    hubCostAnswer,
    hubForecastFileAnswer,
    hubKgupGates,
    hubOutageAnswer,
    hubSelfConsumptionAnswer,
} from "../src/features/public-site/calculator-hub-answers";

const budget = JSON.parse(
    readFileSync(path.resolve("bundle-budget.json"), "utf8"),
) as { instruments: { htmlGzip: number } };

const bundle = readBundle();
const rules = bundle.ruleData.rules;
const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);
const kgupPath = guidePath(instrumentSlugs["kgup-instrument"]);
const outagePath = marketPages.outageCalculator.path;
const selfConsumptionPath = marketPages.selfConsumptionCalculator.path;

const hubTools = [
    { name: "KÜPST", path: kupstPath },
    { name: "Dengesizlik", path: imbalancePath },
    { name: "Sapma maliyeti", path: "/tr/hesapla/sapma-maliyeti/" },
    { name: "KGÜP saatleri", path: kgupPath },
    { name: "Arıza", path: outagePath },
    { name: "Öz tüketim", path: selfConsumptionPath },
    { name: "Kırpma", path: clippingLabPath },
    { name: "Tahmin dosyası", path: forecastFilePath },
] as const;

const hubToolPaths = [
    kupstPath,
    outagePath,
    selfConsumptionPath,
    clippingLabPath,
    forecastFilePath,
] as const;

test("calculator hub answer models compute exact values and handle KGÜP edges (day, night, unknown gates)", () => {
    const cost = hubCostAnswer(rules);
    expect(cost.totalAmount).toBe(2076);
    expect(cost.imbalanceLoss).toBe(1884);
    expect(cost.kupstAmount).toBe(192);
    expect(cost.totalText).toBe("2.076 TL");
    expect(cost.imbalanceText).toBe("1.884 TL");
    expect(cost.kupstText).toBe("192 TL");

    const outage = hubOutageAnswer(rules, "2026-12-10");
    expect(outage.available).toBe(true);
    expect(outage.example).toBe("10:05'te 10 MW kayıp");
    expect(outage.answer).toBe(
        "Toplayıcıya hemen. 12:00–13:00 satışı için son 11:00.",
    );

    const sc = hubSelfConsumptionAnswer();
    expect(sc.example).toBe("200 kW yük, 3 saat");
    expect(sc.answer).toBe("12:00–15:00 arasında");

    const clip = hubClippingAnswer();
    expect(clip.example).toBe("Panel/inverter oranı (DC/AC) 1,4, %20 bulut");
    expect(clip.answer).toBe("Sayaçta kayıp 0 MWh");

    const file = hubForecastFileAnswer();
    expect(file.answer).toBe("24 saat, 63,23 MWh örnek");

    const dated = hubKgupGates(rules, "2026-12-10");
    // Daytime plan-only hour: 10:20 Istanbul (07:20 UTC) -> 11:00–12:00 sale closed, plan 10 dk left
    const planOnly = computeKgupHubAnswer(
        dated,
        new Date("2026-12-10T07:20:00Z"),
    );
    expect(planOnly.available).toBe(true);
    expect(planOnly.answer).toBe("11:00–12:00: satış kapandı, plan 10 dk açık");

    // Daytime sale+plan open hour: 10:35 Istanbul (07:35 UTC) -> 12:00–13:00 sale 25 dk, plan 55 dk
    const daytime = computeKgupHubAnswer(
        dated,
        new Date("2026-12-10T07:35:00Z"),
    );
    expect(daytime.available).toBe(true);
    expect(daytime.answer).toBe("12:00–13:00: satış 25 dk, plan 55 dk açık");

    // Late evening when no open hour remains today: 19:00 Istanbul (16:00 UTC) -> switches to tomorrow
    const night = computeKgupHubAnswer(dated, new Date("2026-12-10T16:00:00Z"));
    expect(night.available).toBe(true);
    expect(night.answer).toMatch(/^Yarın \d{2}:00–\d{2}:00:/);

    // Unknown gates degrade cleanly without throwing
    // The gates of 10 December say nothing about the 11th once their rule has ended.
    const ended = computeKgupHubAnswer(
        dated.filter(({ day }) => day === "2026-12-10"),
        new Date("2026-12-10T16:00:00Z"),
    );
    expect(ended.available).toBe(false);

    const unknown = computeKgupHubAnswer([], new Date("2026-12-10T07:20:00Z"));
    expect(unknown.available).toBe(false);
    expect(unknown.answer).toBe("Bu günün piyasa saatleri bilinmiyor.");
});

test("hub /tr/hesapla/ serves 200, redirects slash-less preserving query, appears in sitemap, and works without JS", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/tr/hesapla", { maxRedirects: 0 });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        calculatorHubPath,
    );

    const noSlashQuery = await request.get("/tr/hesapla?ref=mail", {
        maxRedirects: 0,
    });
    expect(noSlashQuery.status()).toBe(308);
    const redirected = new URL(noSlashQuery.headers().location!, "http://x");
    expect(`${redirected.pathname}${redirected.search}`).toBe(
        `${calculatorHubPath}?ref=mail`,
    );

    const switchEn = await request.get(`${calculatorHubPath}?language=en`, {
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
                `<loc>https://pyracast.app${calculatorHubPath}</loc>`,
            ),
        );
    expect(entry).toContain(
        `<lastmod>${marketPages.calculatorHub.updated}</lastmod>`,
    );

    const noJsContext = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await noJsContext.newPage();
        const response = await page.goto(calculatorHubPath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        const body = await response!.text();
        expect(gzipSync(body).byteLength).toBeLessThanOrEqual(
            budget.instruments.htmlGzip,
        );

        await expect(page).toHaveTitle(
            `${marketPages.calculatorHub.title} | Pyracast`,
        );
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${calculatorHubPath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            marketPages.calculatorHub.description,
        );

        await expect(
            page.getByText(
                "Örnek: 10 Aralık 2026, 12:00–13:00. 10 MWh satıldı ve planlandı, 8 MWh üretildi.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(page.locator("main header p")).toHaveText(
            "Üyelik gerekmez.",
        );

        // SSR answers without JavaScript
        await expect(page.getByTestId("hub-cost-total")).toHaveText("2.076 TL");
        await expect(page.getByTestId("hub-imbalance-amount")).toHaveText(
            "1.884 TL",
        );
        await expect(page.getByTestId("hub-kupst-amount")).toHaveText("192 TL");
        await expect(page.getByTestId("hub-kgup-answer")).toContainText(
            /^\s*(?:Yarın )?\d{2}:00–\d{2}:00:/,
        );
        await expect(page.getByTestId("hub-outage-answer")).toHaveText(
            "Toplayıcıya hemen. 12:00–13:00 satışı için son 11:00.",
        );
        await expect(
            page.getByTestId("hub-self-consumption-answer"),
        ).toHaveText("12:00–15:00 arasında");
        await expect(page.getByTestId("hub-clipping-answer")).toHaveText(
            "Sayaçta kayıp 0 MWh",
        );
        await expect(page.getByTestId("hub-forecast-file-answer")).toHaveText(
            "24 saat, 63,23 MWh örnek",
        );

        // JSON-LD: CollectionPage with ItemList of 8 tools + BreadcrumbList
        const jsonLd = await page
            .locator('script[type="application/ld+json"]')
            .textContent();
        const graph = JSON.parse(jsonLd || "{}")["@graph"] as Record<
            string,
            unknown
        >[];
        const collection = graph.find(
            (n) => n["@type"] === "CollectionPage",
        ) as
            | {
                  mainEntity?: {
                      "@type"?: string;
                      itemListElement?: { name: string; url: string }[];
                  };
              }
            | undefined;
        expect(collection?.mainEntity?.["@type"]).toBe("ItemList");
        expect(collection?.mainEntity?.itemListElement).toHaveLength(8);
        for (const tool of hubTools) {
            expect(collection?.mainEntity?.itemListElement).toContainEqual(
                expect.objectContaining({
                    name: tool.name,
                    url: `https://pyracast.app${tool.path}`,
                }),
            );
        }
        const trail = graph.find((n) => n["@type"] === "BreadcrumbList") as
            | { itemListElement?: { position: number; name: string }[] }
            | undefined;
        expect(trail?.itemListElement).toMatchObject([
            { position: 1, name: "Ana sayfa" },
            { position: 2, name: "Hesaplayıcılar" },
        ]);
    } finally {
        await noJsContext.close();
    }
});

test("hub has zero accessibility violations, zero horizontal overflow at 320/390/1440, and 44px touch targets", async ({
    page,
}) => {
    for (const viewport of [
        { width: 320, height: 844 },
        { width: 390, height: 844 },
        { width: 1440, height: 900 },
    ]) {
        await page.setViewportSize(viewport);
        await page.goto(calculatorHubPath);
        const overflow = await page.evaluate(() => ({
            scrollWidth: document.documentElement.scrollWidth,
            clientWidth: document.documentElement.clientWidth,
        }));
        expect(
            overflow.scrollWidth,
            `horizontal overflow at ${viewport.width}px`,
        ).toBeLessThanOrEqual(overflow.clientWidth);

        if (viewport.width === 390) {
            // Answer visible above the fold without scrolling
            const totalBox = (await page
                .getByTestId("hub-cost-total")
                .boundingBox())!;
            expect(totalBox.y + totalBox.height).toBeLessThanOrEqual(844);
        }

        for (const testId of [
            "hub-tool-imbalance",
            "hub-tool-kupst",
            "hub-tool-deviation",
            "hub-tool-kgup",
            "hub-tool-outage",
            "hub-tool-self-consumption",
            "hub-tool-clipping",
            "hub-tool-forecast-file",
        ]) {
            const box = (await page.getByTestId(testId).boundingBox())!;
            expect(
                box.height,
                `${testId} height at ${viewport.width}px`,
            ).toBeGreaterThanOrEqual(44);
        }

        const actionX = async (id: string) =>
            (await page.getByTestId(id).getByText("Hesapla →").boundingBox())!
                .x;
        expect(await actionX("hub-tool-deviation")).toBeCloseTo(
            await actionX("hub-tool-kupst"),
            0,
        );
        if (viewport.width !== 320) {
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    }
});

test("hub figures match the default figures shown on each linked calculator page", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(calculatorHubPath);

    const hubKupst = (
        await page.getByTestId("hub-kupst-amount").textContent()
    )?.trim();
    const hubImbalance = (
        await page.getByTestId("hub-imbalance-amount").textContent()
    )?.trim();
    const hubOutage = (
        await page.getByTestId("hub-outage-answer").textContent()
    )?.trim();
    const hubSc = (
        await page.getByTestId("hub-self-consumption-answer").textContent()
    )?.trim();
    const hubClip = (
        await page.getByTestId("hub-clipping-answer").textContent()
    )?.trim();

    // KÜPST default matches hub (192 TL vs 192,00 TL)
    await page.goto(kupstPath);
    await expect(page.locator("#hesapla output").first()).toContainText(
        "192,00 TL",
    );
    expect(hubKupst).toBe("192 TL");

    // Imbalance default matches hub (1.884 TL vs 1.884,00 TL)
    await page.goto(imbalancePath);
    await expect(page.locator("#hesapla")).toContainText("1.884");
    expect(hubImbalance).toBe("1.884 TL");

    // Outage sample matches hub (10 MW, 10:05, aggregator -> first open sale hour and deadline)
    await page.goto(outagePath);
    await page.getByRole("button", { name: "Örnek", exact: true }).click();
    await expect(page.getByLabel("Kayıp güç")).toHaveValue("10");
    await expect(page.getByLabel("Başladı")).toHaveValue("10:05");
    await expect(
        page.getByRole("status", { name: "Bildirim kararı" }),
    ).toHaveText("Toplayıcınıza hemen bildirin.");
    const outageMatch = hubOutage?.match(
        /(\d{2}:\d{2}–\d{2}:\d{2}) satışı için son (\d{2}:\d{2})\./,
    );
    expect(outageMatch).not.toBeNull();
    expect(hubOutage).toContain("Toplayıcıya hemen.");
    await expect(page.locator("#yanit")).toContainText(
        `Satışı düzeltilebilen ilk saat ${outageMatch![1]}, son ${outageMatch![2]}.`,
    );

    // Self-consumption optimal matches hub (12:00–15:00)
    await page.goto(selfConsumptionPath);
    await expect(page.locator("#oz-tuketim-araci")).toContainText(
        "12:00–15:00",
    );
    expect(hubSc).toBe("12:00–15:00 arasında");

    // Clipping default matches hub (0 MWh)
    await page.goto(clippingLabPath);
    await expect(page.getByTestId("lost-ac-energy")).toHaveText("0 MWh");
    expect(hubClip).toBe("Sayaçta kayıp 0 MWh");

    // Forecast file default matches hub (24 rows, 63,23 MWh)
    await page.goto(forecastFilePath);
    await expect(
        page.getByTestId("sample-forecast-table").locator("tbody tr"),
    ).toHaveCount(24);
    await expect(page.getByTestId("sample-forecast-table")).toContainText(
        "63,23 MWh",
    );
});

test("nav targets, calculator back bars, breadcrumbs, and /tr/rehber/#hesaplayicilar anchor stay consistent", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });

    // Hub header and footer links
    await page.goto(calculatorHubPath);
    const desktopNav = page.locator("header > div > nav");
    await expect(
        desktopNav.getByRole("link", { name: "Hesaplayıcılar", exact: true }),
    ).toHaveAttribute("href", calculatorHubPath);
    await expect(
        desktopNav.getByRole("link", { name: "Hesaplayıcılar", exact: true }),
    ).toHaveAttribute("aria-current", "page");
    await expect(
        page
            .locator("footer")
            .getByRole("link", { name: "Hesaplayıcılar", exact: true }),
    ).toHaveAttribute("href", calculatorHubPath);
    await expect(
        page
            .locator("footer")
            .getByRole("link", { name: "Rehberler", exact: true }),
    ).toHaveAttribute("href", guideListPath);

    // Tools under /tr/hesapla/ share back link to hub, section aria-current, and Ana sayfa > Hesaplayıcılar > page breadcrumb
    for (const toolPath of hubToolPaths) {
        await page.goto(toolPath);
        await expect(
            page.locator(`main nav a[href="${calculatorHubPath}"]`).first(),
            toolPath,
        ).toContainText("← Hesaplayıcılar");
        await expect(
            desktopNav.getByRole("link", {
                name: "Hesaplayıcılar",
                exact: true,
            }),
            toolPath,
        ).toHaveAttribute("aria-current", "true");
        const jsonLd = await page
            .locator('script[type="application/ld+json"]')
            .textContent();
        const graph = JSON.parse(jsonLd || "{}")["@graph"] as Record<
            string,
            unknown
        >[];
        const trail = graph.find((n) => n["@type"] === "BreadcrumbList") as
            | {
                  itemListElement?: {
                      position: number;
                      name: string;
                      item: string;
                  }[];
              }
            | undefined;
        expect(trail?.itemListElement, toolPath).toMatchObject([
            { position: 1, name: "Ana sayfa" },
            {
                position: 2,
                name: "Hesaplayıcılar",
                item: `https://pyracast.app${calculatorHubPath}`,
            },
            { position: 3, item: `https://pyracast.app${toolPath}` },
        ]);
        await expect(page.locator("main")).toContainText("Santralinizi bulun");
    }

    // Guide index is called Rehberler and keeps #hesaplayicilar anchor with first link "Tüm hesaplayıcılar"
    await page.goto(`${guideListPath}#hesaplayicilar`);
    await expect(page).toHaveTitle(
        "GES rehberleri: KGÜP, KÜPST, dengesizlik, toplayıcı | Pyracast",
    );
    await expect(page.locator("main h1")).toHaveText("Rehberler");
    const strip = page.locator("section#hesaplayicilar");
    await expect(strip).toBeVisible();
    const firstStripLink = strip.locator("a").first();
    await expect(firstStripLink).toContainText("Tüm hesaplayıcılar");
    // The query steps past the old permanent redirect some browsers still keep.
    await expect(firstStripLink).toHaveAttribute(
        "href",
        `${calculatorHubPath}?liste=1`,
    );
    await firstStripLink.click();
    await expect(page.locator("main h1")).toHaveText(
        "Güneş santrali hesaplayıcıları",
    );
    await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
        "href",
        `https://pyracast.app${calculatorHubPath}`,
    );

    // Guides under /tr/rehber/ keep their back link to /tr/rehber/
    await page.goto(kgupPath);
    await expect(
        page.locator(`main nav a[href="${guideListPath}"]`).first(),
    ).toContainText("← Tüm rehberler");
});

test("hub /tr/hesapla/ KGÜP card matches /tr/rehber/kgup/ next open hour at winter dusk and in summer", async ({
    page,
}) => {
    // 1. Model parity at winter dusk (30 Dec 2026 18:37 TRT -> tomorrow 08:00) and summer evening (21 Jun 2027 21:00 TRT -> tomorrow 05:00)
    const winterHub = computeKgupHubAnswer(
        hubKgupGates(rules, "2026-12-30"),
        new Date("2026-12-30T15:37:00Z"),
    );
    expect(winterHub.available).toBe(true);
    if (winterHub.available) {
        expect(winterHub.tomorrow).toBe(true);
        expect(winterHub.hour).toBe(8);
        expect(winterHub.answer).toContain("Yarın 08:00–09:00:");
    }

    const summerHub = computeKgupHubAnswer(
        hubKgupGates(rules, "2027-06-21"),
        new Date("2027-06-21T18:00:00Z"), // 21:00 TRT -> tomorrow 05:00
    );
    expect(summerHub.available).toBe(true);
    if (summerHub.available) {
        expect(summerHub.tomorrow).toBe(true);
        expect(summerHub.hour).toBe(5);
        expect(summerHub.answer).toContain("Yarın 05:00–06:00:");
    }

    // 2. End-to-end browser parity on the server's actual served Istanbul date (independent of calendar),
    //    plus explicit unknown-gates check when browser date is outside the server's 3-day window.
    const probe = await page.request.get(calculatorHubPath);
    const serverDateHeader = probe.headers()["date"];
    expect(serverDateHeader).toBeTruthy();
    const serverDay = plantDay(
        "Europe/Istanbul",
        0,
        new Date(serverDateHeader!),
    );
    const serverEvening = new Date(`${serverDay}T21:15:00+03:00`);
    const expectedServed = computeKgupHubAnswer(
        hubKgupGates(rules, serverDay),
        serverEvening,
    );
    expect(expectedServed.available).toBe(true);
    if (!expectedServed.available) return;
    const expectedSpan = `${String(expectedServed.hour).padStart(2, "0")}:00–${String((expectedServed.hour + 1) % 24).padStart(2, "0")}:00`;

    await page.clock.install({ time: serverEvening });
    await page.goto(calculatorHubPath);
    const kgupCard = page.locator(`main a[href="${kgupPath}"]`).first();
    await expect(kgupCard).toContainText(`Yarın ${expectedSpan}`);
    await kgupCard.click();
    await page.waitForURL(new RegExp(`${kgupPath}$`));
    await expect(page.locator("#kalan")).toContainText(`${expectedSpan} için`);

    // Outside the server's 3-day window: hub refuses borrowed gates; guide refreshes from /kgup-gates.json.
    const distantDay = shiftDay(serverDay, 10);
    await page.clock.setFixedTime(new Date(`${distantDay}T21:15:00+03:00`));
    await page.goto(calculatorHubPath);
    await expect(kgupCard).toContainText(
        "Bu günün piyasa saatleri bilinmiyor.",
    );
    await kgupCard.click();
    await page.waitForURL(new RegExp(`${kgupPath}$`));
    await expect(page.locator('[data-stale="true"]')).toHaveCount(0);
    await expect(page.locator("#kalan")).toContainText("için");
});
