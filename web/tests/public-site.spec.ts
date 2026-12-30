import { readFileSync } from "node:fs";
import path from "node:path";
import { test, expect } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { languageCookieOf } from "./support/language-cookie";
import dataSources from "../src/features/public-site/data-sources.json";
import { contactCopy } from "../src/features/public-site/contact-copy";
import { legalCopy } from "../src/features/public-site/legal-copy";
import { contactEmailMarkup, mailtoHref } from "../src/ui/contact-email";
import { signUpPath } from "../src/lib/chosen-plant";
import { trialPaths, trialUpdated } from "../src/lib/trial-metadata";
import {
    clippingLabPath,
    clippingLabUpdated,
} from "../src/lib/clipping-lab-metadata";
import { eu15Path, eu15Updated } from "../src/lib/eu15-metadata";
import {
    forecastFilePath,
    forecastFileUpdated,
} from "../src/lib/forecast-file-metadata";
import {
    methodologyPath,
    methodologyUpdated,
} from "../src/lib/methodology-metadata";
import {
    timestampAlignmentPath,
    timestampAlignmentUpdated,
} from "../src/lib/timestamp-alignment-metadata";
import {
    guideListPath,
    marketPages,
    publicMetadata,
} from "../src/lib/public-metadata";
import { latestGuideUpdate, readBundle } from "../src/lib/content/store";
import enCore from "../messages/en/core.json";
import trCore from "../messages/tr/core.json";

const pages = [
    {
        path: "/data-sources/",
        language: "en",
        alternate: "/tr/veri-kaynaklari/",
        title: "Data sources",
    },
    {
        path: "/tr/veri-kaynaklari/",
        language: "tr",
        alternate: "/data-sources/",
        title: "Veri kaynakları",
    },
    {
        path: "/",
        language: "en",
        alternate: "/tr/",
        title: "Day-ahead solar power forecasting",
    },
    {
        path: "/tr/",
        language: "tr",
        alternate: "/",
        title: "Güneş santrali (GES) üretim tahmini",
    },
    {
        path: "/privacy/",
        language: "en",
        alternate: "/tr/privacy/",
        title: "Privacy notice",
    },
    {
        path: "/tr/privacy/",
        language: "tr",
        alternate: "/privacy/",
        title: "Gizlilik ve aydınlatma",
    },
    {
        path: "/terms/",
        language: "en",
        alternate: "/tr/terms/",
        title: "Terms of use",
    },
    {
        path: "/tr/terms/",
        language: "tr",
        alternate: "/terms/",
        title: "Kullanım koşulları",
    },
    {
        path: "/data-processing/",
        language: "en",
        alternate: "/tr/data-processing/",
        title: "Data processing",
    },
    {
        path: "/tr/data-processing/",
        language: "tr",
        alternate: "/data-processing/",
        title: "Veri işleme",
    },
    {
        path: "/contact/",
        language: "en",
        alternate: "/tr/iletisim/",
        title: "Contact",
    },
    {
        path: "/tr/iletisim/",
        language: "tr",
        alternate: "/contact/",
        title: "İletişim",
    },
] as const;

test("a public page asks the server for no session", async ({ page }) => {
    const requests: string[] = [];
    page.on("request", (request) =>
        requests.push(new URL(request.url()).pathname),
    );
    await page.goto("/");
    expect(requests.filter((path) => path.startsWith("/api/"))).toEqual([]);
});

for (const entry of pages) {
    test(`public ${entry.path} is readable without JavaScript and has localized search metadata`, async ({
        browser,
        baseURL,
    }) => {
        const context = await browser.newContext({
            baseURL,
            javaScriptEnabled: false,
            locale: entry.language === "en" ? "en-US" : "tr-TR",
            viewport: { width: 320, height: 800 },
            extraHTTPHeaders: {
                "x-pyracast-language": entry.language === "en" ? "tr" : "en",
            },
        });
        try {
            const page = await context.newPage();
            const apiRequests: string[] = [];
            page.on("request", (request) => {
                if (new URL(request.url()).pathname.startsWith("/api/"))
                    apiRequests.push(request.url());
            });
            const response = await page.goto(entry.path);
            expect(response?.status()).toBe(200);
            expect(response?.headers()["x-robots-tag"]).toBeUndefined();
            expect(response?.headers()["content-security-policy"]).toContain(
                "form-action 'self'",
            );
            await expect(page).toHaveTitle(`${entry.title} | Pyracast`);
            await expect(page.locator("html")).toHaveAttribute(
                "lang",
                entry.language,
            );
            await expect(page.locator("h1")).toHaveCount(1);
            await expect(page.locator("h1")).toBeVisible();
            const html = await response!.text();
            const sourcesPage = /data-sources|veri-kaynaklari/.test(entry.path);
            if (!sourcesPage)
                expect(html).not.toMatch(/solcast|open[\s-]?meteo/i);
            if (
                !sourcesPage &&
                !entry.path.endsWith("/terms/") &&
                entry.path !== "/" &&
                entry.path !== "/tr/"
            ) {
                expect(html).not.toMatch(/ep[iİı]a[şs]/i);
            }
            const missingTargets = await page.evaluate(() =>
                [...document.querySelectorAll<HTMLAnchorElement>("a[href]")]
                    .filter(
                        (link) =>
                            link.origin === window.location.origin &&
                            link.pathname === window.location.pathname &&
                            link.hash,
                    )
                    .filter(
                        (link) =>
                            !document.getElementById(
                                decodeURIComponent(link.hash.slice(1)),
                            ),
                    )
                    .map((link) => link.hash),
            );
            expect(missingTargets).toEqual([]);
            if (entry.path === "/" || entry.path === "/tr/") {
                await expect(
                    page.locator(
                        'main a[href="' +
                            signUpPath(entry.path === "/" ? "en" : "tr") +
                            '"]:visible',
                    ),
                ).toHaveCount(2);
                await expect(page.getByRole("combobox")).toHaveCount(0);
                await expect(
                    page.locator("canvas[data-solar-canvas]"),
                ).toHaveCSS("background-image", /field.jpg/);
                const schema = await page
                    .locator('script[type="application/ld+json"]')
                    .textContent();
                expect(JSON.parse(schema!)).toEqual({
                    "@context": "https://schema.org",
                    "@graph": [
                        {
                            "@type": "WebSite",
                            "@id": "https://pyracast.app/#website",
                            name: "Pyracast",
                            url: "https://pyracast.app/",
                            inLanguage: ["en", "tr"],
                            publisher: {
                                "@id": "https://pyracast.app/#organization",
                            },
                        },
                        {
                            "@type": "Organization",
                            "@id": "https://pyracast.app/#organization",
                            name: "Pyracast",
                            url: "https://pyracast.app/",
                            logo: "https://pyracast.app/app/icons/any-512.png",
                            email: "info@pyracast.app",
                            description: expect.stringContaining("Pyracast"),
                            contactPoint: {
                                "@type": "ContactPoint",
                                contactType: "customer service",
                                telephone: "+90 545 849 78 09",
                                email: "info@pyracast.app",
                                availableLanguage: ["en", "tr"],
                            },
                        },
                        {
                            "@type": "SoftwareApplication",
                            "@id": "https://pyracast.app/#software",
                            name: "Pyracast",
                            applicationCategory: "BusinessApplication",
                            operatingSystem: "Web",
                            url: `https://pyracast.app${entry.path}`,
                            inLanguage: entry.path === "/" ? "en" : "tr",
                            description: expect.any(String),
                            publisher: {
                                "@id": "https://pyracast.app/#organization",
                            },
                        },
                    ],
                });
            }
            await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
                "href",
                `https://pyracast.app${entry.path}`,
            );
            await expect(
                page.locator(
                    `link[rel="alternate"][hreflang="${entry.language === "en" ? "tr" : "en"}"]`,
                ),
            ).toHaveAttribute("href", `https://pyracast.app${entry.alternate}`);
            await expect(
                page.locator('meta[name="description"]'),
            ).toHaveAttribute("content", /\S.{30,}/);
            await expect(
                page.locator('meta[property="og:locale"]'),
            ).toHaveAttribute(
                "content",
                entry.language === "en" ? "en_US" : "tr_TR",
            );
            const imagePath =
                entry.language === "tr"
                    ? "/tr/opengraph-image"
                    : "/opengraph-image";
            for (const selector of [
                'meta[property="og:image"]',
                'meta[name="twitter:image"]',
            ]) {
                const imageUrl = await page
                    .locator(selector)
                    .getAttribute("content");
                expect(new URL(imageUrl!).pathname).toBe(imagePath);
            }
            await expect(page.locator('meta[name="robots"]')).toHaveAttribute(
                "content",
                "index, follow",
            );
            await expect(
                page.locator('a[href="mailto:info@pyracast.app"]').first(),
            ).toBeVisible();
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
            ).toBe(true);
            expect(apiRequests).toEqual([]);
            await page.locator("header details summary").click();
            await page
                .locator(
                    `header details a[hreflang="${entry.language === "en" ? "tr" : "en"}"]`,
                )
                .click();
            const chosen = entry.language === "en" ? "tr" : "en";
            await expect(page).toHaveURL(entry.alternate);
            expect((await languageCookieOf(context))?.value).toBe(chosen);
            await page.goto(entry.alternate);
            await expect(page).toHaveURL(entry.alternate);
            await expect(page.locator("html")).toHaveAttribute("lang", chosen);
        } finally {
            await context.close();
        }
    });
}

test("public pages meet accessibility checks at mobile and desktop sizes", async ({
    page,
}) => {
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        for (const path of [
            "/",
            "/tr/privacy/",
            "/terms/",
            "/data-processing/",
            "/tr/iletisim/",
            "/tr/veri-kaynaklari/",
        ]) {
            await page.goto(path);
            const results = await accessibilityViolations(page);
            expect(results).toEqual([]);
        }
    }
});

test("public home pages remain usable with enlarged text and keyboard navigation", async ({
    page,
}) => {
    await page.setViewportSize({ width: 640, height: 900 });
    for (const path of ["/", "/tr/"]) {
        await page.goto(path);
        await page.evaluate(() => {
            document.documentElement.style.fontSize = "200%";
        });
        await page.keyboard.press("Tab");
        await expect(page.locator('a[href="#main-content"]')).toBeFocused();
        await page.keyboard.press("Enter");
        await expect(page).toHaveURL(`${path}#main-content`);
        await expect(page.locator("main")).toBeFocused();
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        await expect(page.getByRole("combobox")).toHaveCount(2);
        await expect(page.getByRole("slider").first()).toBeVisible();
        for (const selector of ["canvas[data-solar-canvas]"]) {
            const canvas = page.locator(selector);
            await expect(canvas).toHaveAttribute("inert", "");
            await expect(canvas).not.toHaveAttribute("aria-hidden");
            expect(await canvas.ariaSnapshot()).toBe("");
            expect(
                await canvas.evaluate((element) => {
                    element.focus();
                    return document.activeElement === element;
                }),
            ).toBe(false);
        }
    }
});

test("search discovery contains only public canonical pages", async ({
    request,
}) => {
    const sitemap = await request.get("/sitemap.xml");
    expect(sitemap.status()).toBe(200);
    const xml = await sitemap.text();
    const entries = [...xml.matchAll(/<url>([\s\S]*?)<\/url>/g)].map(
        ([, block]) => ({
            loc: /<loc>(.*?)<\/loc>/.exec(block!)?.[1],
            lastmod: /<lastmod>(.*?)<\/lastmod>/.exec(block!)?.[1],
        }),
    );
    expect(entries).toEqual([
        { loc: "https://pyracast.app/", lastmod: "2026-12-30" },
        { loc: "https://pyracast.app/tr/", lastmod: "2026-12-30" },
        {
            loc: "https://pyracast.app/privacy/",
            lastmod: legalCopy("en", "privacy").updated,
        },
        {
            loc: "https://pyracast.app/tr/privacy/",
            lastmod: legalCopy("tr", "privacy").updated,
        },
        {
            loc: "https://pyracast.app/terms/",
            lastmod: legalCopy("en", "terms").updated,
        },
        {
            loc: "https://pyracast.app/tr/terms/",
            lastmod: legalCopy("tr", "terms").updated,
        },
        {
            loc: "https://pyracast.app/data-processing/",
            lastmod: legalCopy("en", "data-processing").updated,
        },
        {
            loc: "https://pyracast.app/tr/data-processing/",
            lastmod: legalCopy("tr", "data-processing").updated,
        },
        {
            loc: "https://pyracast.app/contact/",
            lastmod: legalCopy("en", "contact").updated,
        },
        {
            loc: "https://pyracast.app/tr/iletisim/",
            lastmod: legalCopy("tr", "contact").updated,
        },
        {
            loc: "https://pyracast.app/data-sources/",
            lastmod: dataSources.updated,
        },
        {
            loc: "https://pyracast.app/tr/veri-kaynaklari/",
            lastmod: dataSources.updated,
        },
        {
            loc: `https://pyracast.app${trialPaths.en}`,
            lastmod: trialUpdated,
        },
        {
            loc: `https://pyracast.app${trialPaths.tr}`,
            lastmod: trialUpdated,
        },
        { loc: "https://pyracast.app/deviation-cost/", lastmod: undefined },
        {
            loc: "https://pyracast.app/tr/hesapla/sapma-maliyeti/",
            lastmod: undefined,
        },
        ...Object.values(marketPages).map(({ path, updated }) => ({
            loc: `https://pyracast.app${path}`,
            lastmod:
                path === guideListPath
                    ? latestGuideUpdate(readBundle().articles, updated)
                    : updated,
        })),
        {
            loc: `https://pyracast.app${clippingLabPath}`,
            lastmod: clippingLabUpdated,
        },
        {
            loc: `https://pyracast.app${forecastFilePath}`,
            lastmod: forecastFileUpdated,
        },
        {
            loc: `https://pyracast.app${eu15Path}`,
            lastmod: eu15Updated,
        },
        {
            loc: `https://pyracast.app${methodologyPath}`,
            lastmod: methodologyUpdated,
        },
        {
            loc: `https://pyracast.app${timestampAlignmentPath}`,
            lastmod: timestampAlignmentUpdated,
        },
        ...readBundle().articles.map(({ meta }) => ({
            loc: `https://pyracast.app${meta.path}`,
            lastmod: meta.updated,
        })),
    ]);
    expect(xml).toContain('hreflang="tr"');
    expect(xml).toContain('hreflang="en"');
    const robots = await request.get("/robots.txt");
    expect(await robots.text()).toContain(
        "Sitemap: https://pyracast.app/sitemap.xml",
    );
    expect(await robots.text()).toContain("Disallow: /api/");
    const app = await request.get("/app/");
    expect(app.headers()["x-robots-tag"]).toBe("noindex, nofollow");
    expect(await app.text()).toMatch(
        /name="robots" content="noindex, nofollow"/,
    );
    for (const path of ["/opengraph-image", "/tr/opengraph-image"]) {
        const image = await request.get(path);
        expect(image.status()).toBe(200);
        expect(image.headers()["content-type"]).toContain("image/png");
        const data = await image.body();
        expect(data.readUInt32BE(16)).toBe(1200);
        expect(data.readUInt32BE(20)).toBe(630);
    }
});

test("every page names the brand mark as its SVG, PNG and ICO favicons", async ({
    page,
    request,
}) => {
    for (const path of ["/", "/tr/", "/app/"]) {
        await page.goto(path);
        const svgLink = page.locator('link[rel="icon"][type="image/svg+xml"]');
        await expect(svgLink, path).toHaveCount(1);
        const href = await svgLink.getAttribute("href");
        expect(new URL(href!, page.url()).pathname, path).toBe("/icon.svg");
        const pngLink = page.locator('link[rel="icon"][type="image/png"]');
        await expect(pngLink, path).toHaveAttribute(
            "href",
            /\/app\/icons\/any-192\.png$/,
        );
        await expect(pngLink, path).toHaveAttribute("sizes", "192x192");
        const icoLink = page.locator('link[rel="icon"][href$="/favicon.ico"]');
        await expect(icoLink, path).toHaveCount(1);
    }
    const icon = await request.get("/icon.svg");
    expect(icon.status()).toBe(200);
    expect(icon.headers()["content-type"]).toContain("image/svg+xml");
    const mark = await icon.text();
    expect(mark).toContain(
        '<path fill="#FFB545" d="M0 48a48 48 0 0 1 96 0Z"/>',
    );
    expect(mark).toContain('aria-label="pyracast"');

    const ico = await request.get("/favicon.ico");
    expect(ico.status()).toBe(200);
    const icoBytes = await ico.body();
    expect(icoBytes.readUInt16LE(0)).toBe(0);
    expect(icoBytes.readUInt16LE(2)).toBe(1);
    expect(icoBytes.readUInt16LE(4)).toBe(3);
});

test("discovery files are served without page headers", async ({ request }) => {
    for (const path of [
        "/sitemap.xml",
        "/robots.txt",
        "/icon.svg",
        "/opengraph-image",
        "/tr/opengraph-image",
        "/identity/google.png",
    ]) {
        const response = await request.get(path);
        expect(response.status(), path).toBe(200);
        const headers = response.headers();
        expect(headers["x-robots-tag"], path).toBeUndefined();
        expect(headers["content-security-policy"], path).toBeUndefined();
        expect(headers["cache-control"], path).not.toBe("private, no-store");
    }
});

test("an unknown path answers a localized not-found page", async ({ page }) => {
    const response = await page.goto("/tr/foo/");
    expect(response?.status()).toBe(404);
    expect(response?.headers()["x-robots-tag"]).toBe("noindex, nofollow");
    await expect(page).toHaveTitle("Sayfa bulunamadı | Pyracast");
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    await expect(page.locator("h1")).toHaveText("Sayfa bulunamadı");
    await expect(
        page.getByRole("heading", { name: "Page not found", exact: true }),
    ).toBeVisible();
    await expect(page.locator('link[href*="/solar/motion.css"]')).toHaveCount(
        0,
    );

    const enHome = page.getByRole("link", {
        name: "Go to the homepage",
        exact: true,
    });
    const trHome = page.getByRole("link", {
        name: "Ana sayfaya git",
        exact: true,
    });
    const trCalculators = page.locator("main").getByRole("link", {
        name: "Hesaplayıcılar",
        exact: true,
    });
    const trGuides = page.locator("main").getByRole("link", {
        name: "Rehberler",
        exact: true,
    });
    await expect(enHome).toHaveAttribute("href", "/");
    await expect(trHome).toHaveAttribute("href", "/tr/");
    await expect(trCalculators).toHaveAttribute("href", "/tr/hesapla/");
    await expect(trGuides).toHaveAttribute("href", "/tr/rehber/");

    const introColor = await page
        .locator("main p")
        .nth(1)
        .evaluate((el) => getComputedStyle(el).color);
    for (const [label, link] of [
        ["enHome", enHome],
        ["trHome", trHome],
        ["trCalculators", trCalculators],
        ["trGuides", trGuides],
    ] as const) {
        const style = await link.evaluate((el) => {
            const s = getComputedStyle(el);
            return {
                color: s.color,
                decoration: s.textDecorationLine,
                height: el.getBoundingClientRect().height,
            };
        });
        expect(style.decoration, label).toContain("underline");
        expect(style.color, label).not.toBe(introColor);
        expect(style.height, label).toBeGreaterThanOrEqual(44);
    }
    expect(await accessibilityViolations(page)).toEqual([]);
    await expect(page.locator('meta[name="robots"]').first()).toHaveAttribute(
        "content",
        /noindex/,
    );

    // Without motion.css on 404, phone mobile sheet and footer still align cleanly.
    await page.setViewportSize({ width: 390, height: 844 });
    const notFoundDetails = page.locator("header details[data-mobile-menu]");
    await notFoundDetails.locator("summary").click();
    await expect(notFoundDetails.locator("[data-mobile-top]")).toHaveCSS(
        "display",
        "flex",
    );
    await expect(notFoundDetails.locator("[data-mobile-top]")).toHaveCSS(
        "justify-content",
        "space-between",
    );
    const termsLink = page
        .locator("footer nav")
        .getByRole("link", { name: "Kullanım koşulları" });
    await expect(termsLink).toHaveCSS("justify-content", /^(flex|flow)-start$/);
    const termsTextOffset = await termsLink.evaluate((el) => {
        const range = document.createRange();
        range.selectNodeContents(el);
        return (
            range.getBoundingClientRect().left - el.getBoundingClientRect().left
        );
    });
    expect(termsTextOffset).toBeLessThanOrEqual(1);
    await page.setViewportSize({ width: 1280, height: 720 });

    // Under /app/, 404 keeps app-return links and omits public guide link.
    const appResponse = await page.goto("/app/no-such-page/");
    expect(appResponse?.status()).toBe(404);
    await expect(
        page.getByRole("link", { name: "Go to the app", exact: true }),
    ).toHaveAttribute("href", "/app/");
    await expect(
        page.getByRole("link", { name: "Uygulamaya git", exact: true }),
    ).toHaveAttribute("href", "/app/");
    await expect(
        page.locator("main").getByRole("link", {
            name: "Rehberler",
            exact: true,
        }),
    ).toHaveCount(0);
    await expect(
        page.locator("main").getByRole("link", {
            name: "Hesaplayıcılar",
            exact: true,
        }),
    ).toHaveCount(0);
});

function retentionPeriods() {
    const source = readFileSync(
        path.resolve("../src/pyracast/retention.py"),
        "utf8",
    ).replaceAll("\r\n", "\n");
    const table = /^RETENTION = \(\n(.*?)^\)$/ms.exec(source);
    expect(table, "the RETENTION table").not.toBeNull();
    return table![1]!
        .split("\n")
        .filter((line) => line.trim())
        .map((line) => {
            const entry =
                /^ {4}Retention\("(\w+)", timedelta\((?:0|days=(\d+))\), \w+\),$/.exec(
                    line,
                );
            expect(entry, line).not.toBeNull();
            return { rows: entry![1]!, days: Number(entry![2] ?? 0) };
        });
}

test("the privacy notice names every period of the retention table in both languages", () => {
    const periods = retentionPeriods();
    expect(periods.length).toBeGreaterThan(0);
    const wording = {
        en: { days: "days", years: "years", expiry: "when they expire" },
        tr: { days: "gün", years: "yıl", expiry: "süresi dolduğunda" },
    } as const;
    for (const language of ["en", "tr"] as const) {
        const privacy = legalCopy(language, "privacy");
        const text = privacy.sections
            .filter(({ id }) => id === "purposes" || id === "retention")
            .flatMap((section) => [
                ...(section.paragraphs ?? []),
                ...(section.table?.rows.flat() ?? []),
            ])
            .join(" ");
        for (const { rows, days } of periods) {
            // Satellite irradiance is weather data, not personal data.
            if (rows === "satellite_light") continue;
            if (days === 0)
                expect(text, `${language} ${rows}`).toContain(
                    wording[language].expiry,
                );
            else if (days % 365 === 0)
                expect(text, `${language} ${rows}`).toMatch(
                    new RegExp(
                        `(?<!\\d)(?:${days} ${wording[language].days}|${days / 365} ${wording[language].years})`,
                    ),
                );
            else
                expect(text, `${language} ${rows}`).toMatch(
                    new RegExp(`(?<!\\d)${days} ${wording[language].days}`),
                );
        }
    }
});

test("the legal pages keep app names, avoid legalese and placeholders, and reveal optional contact fields only when set", () => {
    const kinds = ["privacy", "terms", "data-processing", "contact"] as const;
    for (const kind of kinds) {
        const english = JSON.stringify(legalCopy("en", kind));
        expect(english, kind).not.toMatch(/\{[a-zA-Z]+\}/);
        expect(english, kind).not.toMatch(
            /two-factor|sign-ins|solcast|open[\s-]?meteo|europe-west|plantDraft\.v\d/i,
        );
        const turkish = JSON.stringify(legalCopy("tr", kind));
        expect(turkish, kind).not.toMatch(/\{[a-zA-Z]+\}/);
        expect(turkish, kind).not.toMatch(
            /\bişbu\b|solcast|open[\s-]?meteo|europe-west|plantDraft\.v\d/i,
        );
    }
    for (const [language, catalogue] of [
        ["en", enCore],
        ["tr", trCore],
    ] as const) {
        const storage = legalCopy(language, "privacy").sections.find(
            ({ id }) => id === "storage",
        );
        expect(storage!.paragraphs!.join(" "), language).toContain(
            catalogue.KeptFigures.label,
        );
    }
    for (const [language, expected] of [
        [
            "en",
            [
                "Home page sky and sun path",
                "country, region, approximate city, coordinates and time zone",
                "approximate location for the home page and default language",
                "Not stored by Pyracast; used only while the page is open.",
                "We do not use it for profiling or tracking.",
                "change the city on the page",
            ],
        ],
        [
            "tr",
            [
                "Ana sayfadaki gökyüzü ve güneş yolu",
                "ülke, bölge, yaklaşık şehir, koordinatlar ve saat dilimi",
                "ana sayfa için yaklaşık konum ve varsayılan dil",
                "Pyracast tarafından saklanmaz; yalnızca sayfa açıkken kullanılır.",
                "Bu veriyle profil çıkarmaz, sizi izlemeyiz.",
                "Şehri sayfadan değiştirebilirsiniz",
            ],
        ],
    ] as const) {
        const privacyText = JSON.stringify(legalCopy(language, "privacy"));
        for (const phrase of expected) {
            expect(privacyText, `${language}: ${phrase}`).toContain(phrase);
        }
    }
    const defaultContact = legalCopy("tr", "contact").sections.find(
        ({ id }) => id === "operator",
    );
    expect(defaultContact!.facts).toContainEqual({
        label: "Telefon",
        value: "+90 545 849 78 09",
        href: "tel:+905458497809",
    });
    expect(defaultContact!.facts!.map((fact) => fact.label)).not.toContain(
        "Vergi numarası",
    );
    const fullContact = legalCopy("tr", "contact", {
        fullAddress: "Örnek Mah. No: 5, Beşiktaş, İstanbul",
        phone: "+90 212 000 00 00",
        taxNumber: "1234567890",
    }).sections.find(({ id }) => id === "operator");
    expect(fullContact!.facts).toEqual(
        expect.arrayContaining([
            {
                label: "Adres",
                value: "Örnek Mah. No: 5, Beşiktaş, İstanbul, Türkiye",
            },
            {
                label: "Telefon",
                value: "+90 212 000 00 00",
                href: "tel:+902120000000",
            },
            { label: "Vergi numarası", value: "1234567890" },
        ]),
    );
    const blankPhoneContact = legalCopy("tr", "contact", { phone: "   " });
    expect(blankPhoneContact.operator.phone).toBeUndefined();
    expect(
        blankPhoneContact.sections
            .find(({ id }) => id === "operator")!
            .facts!.map((fact) => fact.label),
    ).not.toContain("Telefon");
    expect(legalCopy("tr", "contact").summary).toBeUndefined();
    expect(legalCopy("en", "contact").summary).toBeUndefined();
    expect(legalCopy("tr", "privacy").summary?.length).toBeGreaterThan(0);
});

for (const [language, path] of [
    ["en", "/data-sources/"],
    ["tr", "/tr/veri-kaynaklari/"],
] as const)
    test(`${path} names every source with its credit, terms and full notice`, async ({
        page,
    }) => {
        await page.goto(path);
        const rows = page.getByRole("table").first().getByRole("row");
        await expect(rows).toHaveCount(dataSources.sources.length + 1);
        for (const [index, source] of dataSources.sources.entries()) {
            const row = rows.nth(index + 1);
            await expect(row.getByRole("rowheader")).toHaveText(source.name);
            await expect(row).toContainText(source[language]);
            await expect(row).toContainText(source.credit);
            for (const [name, href] of Object.entries(source.links))
                await expect(
                    row.getByRole("link", { name, exact: true }),
                ).toHaveAttribute("href", href);
            if (source.notice)
                await expect(
                    page.locator(`#notice-${source.id} td`),
                ).toHaveText(source.notice);
        }
    });

test("public footers link legal and EN discovery pages in both languages", async ({
    page,
}) => {
    for (const [home, expected] of [
        [
            "/",
            [
                ["How we measure", methodologyPath],
                ["EU 15-min", eu15Path],
                ["Timestamp alignment", timestampAlignmentPath],
                ["Terms", "/terms/"],
                ["Privacy", "/privacy/"],
                ["Data processing", "/data-processing/"],
                ["Data sources", "/data-sources/"],
                ["Contact", "/contact/"],
            ],
        ],
        [
            "/tr/",
            [
                ["Hesaplayıcılar", "/tr/hesapla/"],
                ["Rehberler", "/tr/rehber/"],
                ["Kullanım koşulları", "/tr/terms/"],
                ["Gizlilik", "/tr/privacy/"],
                ["Veri işleme", "/tr/data-processing/"],
                ["Veri kaynakları", "/tr/veri-kaynaklari/"],
                ["İletişim", "/tr/iletisim/"],
            ],
        ],
    ] as const) {
        await page.goto(home);
        const footer = page.locator("footer");
        for (const [name, href] of expected) {
            await expect(
                footer.getByRole("link", { name, exact: true }),
            ).toHaveAttribute("href", href);
        }
    }
});

test("EU 15-min and methodology CTAs maintain >= 4.5:1 WCAG contrast and >= 44px height at 390px and 1440px", async ({
    page,
}) => {
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        for (const [route, secondaryName] of [
            [eu15Path, "See how Pyracast works"],
            [methodologyPath, "Explore EU 15-min imbalance"],
        ] as const) {
            await page.goto(route);
            for (const name of ["Start free trial", secondaryName]) {
                const cta = page
                    .locator("main")
                    .getByRole("link", { name, exact: true });
                await cta.scrollIntoViewIfNeeded();
                await expect(cta, `${route} ${name} @${width}`).toBeVisible();
                const metrics = await cta.evaluate((el) => {
                    const parseRgb = (raw: string) => {
                        const match =
                            /rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:[,/\s]+([\d.]+))?/.exec(
                                raw,
                            );
                        if (!match) return [0, 0, 0, 1] as const;
                        return [
                            Number(match[1]),
                            Number(match[2]),
                            Number(match[3]),
                            match[4] === undefined ? 1 : Number(match[4]),
                        ] as const;
                    };
                    const effectiveBg = (
                        node: Element | null,
                    ): readonly [number, number, number] => {
                        let cur: Element | null = node;
                        while (cur) {
                            const [r, g, b, a] = parseRgb(
                                getComputedStyle(cur).backgroundColor,
                            );
                            if (a >= 0.99) return [r, g, b];
                            cur = cur.parentElement;
                        }
                        return [255, 255, 255];
                    };
                    const luminance = ([r, g, b]: readonly [
                        number,
                        number,
                        number,
                    ]) => {
                        const chan = (v: number) => {
                            const s = v / 255;
                            return s <= 0.03928
                                ? s / 12.92
                                : ((s + 0.055) / 1.055) ** 2.4;
                        };
                        return (
                            0.2126 * chan(r) +
                            0.7152 * chan(g) +
                            0.0722 * chan(b)
                        );
                    };
                    const [fr, fg, fb] = parseRgb(getComputedStyle(el).color);
                    const bg = effectiveBg(el);
                    const l1 = luminance([fr, fg, fb]);
                    const l2 = luminance(bg);
                    const contrast =
                        (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                    return {
                        contrast,
                        height: el.getBoundingClientRect().height,
                    };
                });
                expect(
                    metrics.contrast,
                    `${route} "${name}" contrast at ${width}px`,
                ).toBeGreaterThanOrEqual(4.5);
                expect(
                    metrics.height,
                    `${route} "${name}" height at ${width}px`,
                ).toBeGreaterThanOrEqual(44);
            }
        }
    }
});

test("responsive header switches cleanly at 1120px, polishes full-width mobile disclosure UX, and enforces >= 44px contact tap targets", async ({
    page,
}) => {
    test.slow();
    await page.setViewportSize({ width: 1120, height: 800 });
    for (const [home, menuLabel, trialLabel] of [
        ["/", "Menu", "Create an account"],
        ["/tr/", "Menü", "Hesap açın"],
    ] as const) {
        await page.goto(home);
        await expect(page.locator("header details")).toBeVisible();
        await expect(
            page
                .locator("header")
                .getByRole("link", { name: trialLabel, exact: true }),
        ).toBeVisible();
        await expect(
            page.locator("header summary", { hasText: "" }),
        ).toHaveAttribute("aria-label", menuLabel);
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
    }

    for (const width of [390, 360, 320] as const) {
        await page.setViewportSize({ width, height: 844 });
        await page.goto("/tr/");
        const details = page.locator("header details[data-mobile-menu]");
        const summary = details.locator("summary");

        // Collapsed mobile bar shows logo + account CTA + menu directly without language or sign-in clutter.
        const barTrial = page
            .locator("header > div > div > a")
            .filter({ hasText: "Hesap açın" });
        await expect(barTrial).toBeVisible();
        expect(
            (await barTrial.boundingBox())!.height,
            `bar trial height at ${width}px`,
        ).toBeGreaterThanOrEqual(44);
        await expect(
            page
                .locator("header")
                .getByRole("link", { name: "Giriş yap", exact: true }),
        ).toBeHidden();

        await summary.focus();
        const outlineWidth = await summary.evaluate((el) =>
            Number.parseFloat(getComputedStyle(el).outlineWidth),
        );
        expect(outlineWidth, `focus ring at ${width}px`).toBeGreaterThanOrEqual(
            2,
        );

        await summary.click();
        await expect(details).toHaveAttribute("open", "");
        await expect(details).toHaveCSS("border-top-width", "0px");
        await expect(summary).toHaveCSS("margin-bottom", "0px");
        const panel = details.locator("nav");
        const panelBox = (await panel.boundingBox())!;
        expect(
            panelBox.x,
            `full-width panel x at ${width}px`,
        ).toBeLessThanOrEqual(1);
        expect(
            Math.abs(panelBox.width - width),
            `full-width panel width at ${width}px`,
        ).toBeLessThanOrEqual(2);

        // Language switch and sign-in sit at the top of the full-width sheet, above primary links.
        const sheetLang = panel.getByRole("link", {
            name: "English",
            exact: true,
        });
        const sheetLogin = panel.getByRole("link", {
            name: "Giriş yap",
            exact: true,
        });
        const firstNavLink = panel.getByRole("link", {
            name: "Nasıl çalışır",
            exact: true,
        });
        await expect(firstNavLink).toHaveCSS("font-size", "16px");
        const langBox = (await sheetLang.boundingBox())!;
        const loginBox = (await sheetLogin.boundingBox())!;
        const firstNavBox = (await firstNavLink.boundingBox())!;
        if (width === 390) {
            const brandBox = (await page
                .locator("header > div > a")
                .first()
                .boundingBox())!;
            expect(Math.abs(firstNavBox.x - brandBox.x)).toBeLessThanOrEqual(2);
        }
        expect(langBox.width).toBeGreaterThanOrEqual(44);
        expect(langBox.height).toBeGreaterThanOrEqual(44);
        expect(loginBox.width).toBeGreaterThanOrEqual(44);
        expect(loginBox.height).toBeGreaterThanOrEqual(44);
        expect(langBox.y + langBox.height).toBeLessThanOrEqual(
            firstNavBox.y + 2,
        );
        expect(loginBox.y + loginBox.height).toBeLessThanOrEqual(
            firstNavBox.y + 2,
        );

        const scrim = details.locator("[data-scrim]");
        await expect(scrim).toBeVisible();
        const scrimBox = (await scrim.boundingBox())!;
        expect(scrimBox.width).toBeGreaterThanOrEqual(width - 2);
        expect(scrimBox.height).toBeGreaterThan(200);

        await expect(
            panel.getByRole("link", {
                name: "Hesap açın",
                exact: true,
            }),
        ).toHaveCount(0);
        await expect(barTrial).toBeVisible();

        // Escape closes disclosure immediately, returns focus to summary, and Tab never enters closed sheet.
        await sheetLogin.focus();
        await page.keyboard.press("Escape");
        await expect(details).not.toHaveAttribute("open", "");
        await expect(summary).toBeFocused();
        await page.keyboard.press("Tab");
        await expect(page.locator("header details :focus")).toHaveCount(0);

        // Outside tap on backdrop scrim dismisses disclosure.
        await summary.click();
        await expect(details).toHaveAttribute("open", "");
        await page.mouse.click(
            Math.round(width / 2),
            Math.min(820, Math.round(panelBox.y + panelBox.height + 24)),
        );
        await expect(details).not.toHaveAttribute("open", "");

        // Same-page anchor link closes disclosure and navigates to hash.
        await summary.click();
        await expect(details).toHaveAttribute("open", "");
        await panel
            .getByRole("link", { name: "Nasıl çalışır", exact: true })
            .click();
        await expect(details).not.toHaveAttribute("open", "");
        await expect(page).toHaveURL(/\/tr\/#how$/);
    }

    // Scrollable on zoomed/short mobile screens.
    await page.setViewportSize({ width: 390, height: 320 });
    await page.goto("/tr/");
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-solar-ready",
        "",
    );
    await page.evaluate(() => {
        document.documentElement.style.fontSize = "180%";
    });
    const zoomedDetails = page.locator("header details[data-mobile-menu]");
    await zoomedDetails.locator("summary").click();
    const zoomedNav = await zoomedDetails.locator("nav").evaluate((el) => {
        const rect = el.getBoundingClientRect();
        return {
            overflowY: getComputedStyle(el).overflowY,
            bottom: rect.bottom,
            scrollHeight: el.scrollHeight,
            clientHeight: el.clientHeight,
        };
    });
    expect(zoomedNav.overflowY).toBe("auto");
    expect(zoomedNav.bottom).toBeLessThanOrEqual(321);
    expect(zoomedNav.scrollHeight).toBeGreaterThan(zoomedNav.clientHeight);
    await page.evaluate(() => {
        document.documentElement.style.fontSize = "";
    });

    // Mobile contact links (tel: & mailto:) meet >= 44px height across home and contact pages.
    await page.setViewportSize({ width: 390, height: 844 });
    for (const route of ["/", "/tr/", "/contact/", "/tr/iletisim/"]) {
        await page.goto(route);
        const contactLinks = page.locator(
            'address a[href^="tel:"], address a[href^="mailto:"], footer a[href^="mailto:"], dl a[href^="tel:"], dl a[href^="mailto:"]',
        );
        const count = await contactLinks.count();
        expect(count, route).toBeGreaterThanOrEqual(1);
        for (let i = 0; i < count; i++) {
            const box = (await contactLinks.nth(i).boundingBox())!;
            expect(
                box.height,
                `${route} contact link ${i} height`,
            ).toBeGreaterThanOrEqual(44);
        }
    }
});

test("privacy tables turn rows into stacked blocks at 390 px without horizontal overflow, and short contact omits the jump list", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    for (const path of ["/privacy/", "/tr/privacy/"]) {
        await page.goto(path);
        const tables = page.locator("main table");
        await expect(tables).toHaveCount(3);
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        const rowDisplay = await tables
            .first()
            .locator("tbody tr")
            .first()
            .evaluate((el) => getComputedStyle(el).display);
        expect(rowDisplay).toBe("block");
        const labelDisplay = await tables
            .first()
            .locator("tbody td span")
            .first()
            .evaluate((el) => getComputedStyle(el).display);
        expect(labelDisplay).toBe("block");
        const captionBox = await tables
            .first()
            .locator("caption")
            .boundingBox();
        expect(captionBox!.width).toBeGreaterThan(200);
        await expect(page.locator("main nav ol a").first()).toBeVisible();
    }
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto("/privacy/");
    const desktopRowDisplay = await page
        .locator("main table")
        .first()
        .locator("tbody tr")
        .first()
        .evaluate((el) => getComputedStyle(el).display);
    expect(desktopRowDisplay).toBe("table-row");
    await page.goto("/contact/");
    await expect(page.locator("main nav")).toHaveCount(0);
});

test("mobile header shows logo, trial CTA and menu directly while keeping >= 44x44 sheet utility targets without overflow", async ({
    page,
}) => {
    for (const viewport of [
        { width: 390, height: 844 },
        { width: 360, height: 844 },
        { width: 320, height: 800 },
    ]) {
        await page.setViewportSize(viewport);
        await page.goto("/");
        const header = page.locator("header");
        const barTrial = header
            .locator(":scope > div > div > a")
            .filter({ hasText: "Create an account" });
        const summary = header.locator("details summary");
        await expect(barTrial).toBeVisible();
        await expect(summary).toBeVisible();
        expect(
            (await barTrial.boundingBox())!.height,
            `Trial height at ${viewport.width}px`,
        ).toBeGreaterThanOrEqual(44);
        const menuBox = (await summary.boundingBox())!;
        expect(
            menuBox.width,
            `Menu width at ${viewport.width}px`,
        ).toBeGreaterThanOrEqual(44);
        expect(
            menuBox.height,
            `Menu height at ${viewport.width}px`,
        ).toBeGreaterThanOrEqual(44);

        await summary.click();
        for (const name of ["Türkçe", "Sign in"] as const) {
            const link = header
                .locator("details nav")
                .getByRole("link", { name, exact: true });
            await expect(link).toBeVisible();
            const box = (await link.boundingBox())!;
            expect(
                box.width,
                `${name} width at ${viewport.width}px`,
            ).toBeGreaterThanOrEqual(44);
            expect(
                box.height,
                `${name} height at ${viewport.width}px`,
            ).toBeGreaterThanOrEqual(44);
        }
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
            `overflow at ${viewport.width}px`,
        ).toBe(true);
    }
});

test("the link preview image is described as the page metadata describes it", () => {
    for (const [language, route] of [
        ["en", "src/app/opengraph-image.tsx"],
        ["tr", "src/app/tr/opengraph-image.tsx"],
    ] as const) {
        const source = readFileSync(path.resolve(route), "utf8");
        const alt = /export const alt = "([^"]+)";/.exec(source)?.[1];
        expect(alt, language).toBeDefined();
        expect(publicMetadata(language, "home").openGraph?.images).toEqual([
            expect.objectContaining({ alt }),
        ]);
    }
});

// Cloudflare's e-mail obfuscation as far as these pages meet it: it replaces addresses in the served
// markup, and leaves scripts and whatever stands between its email_off comments.
function obfuscated(html: string): string {
    const hidden =
        '<a href="/cdn-cgi/l/email-protection" class="__cf_email__">[email&#160;protected]</a>';
    return html
        .split(
            /(<!--email_off-->[\s\S]*?<!--\/email_off-->|<script\b[\s\S]*?<\/script\b[^>]*>)/i,
        )
        .map((part, index) =>
            index % 2
                ? part
                : part
                      .replace(
                          /<a\b[^>]*href="mailto:[^"]*"[^>]*>[\s\S]*?<\/a>/gi,
                          hidden,
                      )
                      .replace(/[\w.+-]+@pyracast\.app/g, hidden),
        )
        .join("");
}

for (const entry of pages) {
    test(`public ${entry.path} keeps its address through the proxy's rewrite`, async ({
        context,
        page,
    }) => {
        // The development server's socket counts as local network access from a rewritten document.
        await context.grantPermissions(["local-network-access"]);
        const errors: string[] = [];
        page.on("pageerror", (error) => errors.push(error.message));
        page.on("console", (message) => {
            if (message.type() === "error") errors.push(message.text());
        });
        await page.route(`**${entry.path}`, async (route) => {
            const response = await route.fetch();
            await route.fulfill({
                response,
                body: obfuscated(await response.text()),
            });
        });
        await page.goto(entry.path);
        // The installed clock stops page timers, so poll from here until React has hydrated.
        await expect
            .poll(() =>
                page.evaluate(() =>
                    Object.keys(document.querySelector("footer nav")!).some(
                        (key) => key.startsWith("__reactFiber"),
                    ),
                ),
            )
            .toBe(true);
        await page.waitForLoadState("networkidle");
        await expect(page.locator('a[href*="email-protection"]')).toHaveCount(
            0,
        );
        await expect(
            page.locator("footer").getByRole("link", {
                name: "info@pyracast.app",
            }),
        ).toHaveAttribute("href", "mailto:info@pyracast.app");
        expect(errors).toEqual([]);
    });
}

test("contact pages open with operator lead, six RFC 6068 mailto drafts, practices, legal anchors, and security.txt link", async ({
    page,
    request,
}) => {
    for (const [language, route, securityLabel] of [
        ["tr", "/tr/iletisim/", "Güvenlik bildirimi (security.txt)"],
        ["en", "/contact/", "Security reporting (security.txt)"],
    ] as const) {
        const copy = contactCopy[language];
        const copyJson = JSON.stringify(copy);
        expect(copyJson, language).not.toMatch(
            /two-factor|sign-ins|solcast|open[\s-]?meteo|europe-west|\bişbu\b|ep[iİı]a[şs]/i,
        );

        const rawResponse = await request.get(route);
        expect(rawResponse.status(), route).toBe(200);
        const rawHtml = await rawResponse.text();
        for (const draft of copy.drafts) {
            const expectedHref = mailtoHref({
                subject: draft.subject,
                body: draft.body,
            });
            const htmlHref = expectedHref.replaceAll("&", "&amp;");
            expect(rawHtml, `${language}:${draft.id}`).toContain(
                `<!--email_off--><a href="${htmlHref}">${draft.action}</a><!--/email_off-->`,
            );
        }

        for (const viewport of [
            { width: 390, height: 844 },
            { width: 1440, height: 900 },
        ]) {
            await page.setViewportSize(viewport);
            const apiRequests: string[] = [];
            const onRequest = (req: { url: () => string }) => {
                if (new URL(req.url()).pathname.startsWith("/api/"))
                    apiRequests.push(req.url());
            };
            page.on("request", onRequest);
            await page.goto(route);
            page.off("request", onRequest);

            expect(apiRequests, route).toEqual([]);
            await expect(page.locator("main form")).toHaveCount(0);
            await expect(page.locator("main nav")).toHaveCount(0);
            await expect(page.locator("#operator")).toBeVisible();
            await expect(page.locator("#requests")).toBeVisible();
            await expect(
                page
                    .locator("#requests")
                    .getByRole("link", { name: securityLabel, exact: true }),
            ).toHaveAttribute("href", "/.well-known/security.txt");
            await expect(
                page
                    .locator("main address")
                    .getByRole("link", { name: "info@pyracast.app" }),
            ).toHaveCount(1);
            await expect(
                page
                    .locator("main address")
                    .getByRole("link", { name: "info@pyracast.app" }),
            ).toBeVisible();
            await expect(
                page.locator('main a[href="mailto:info@pyracast.app"]'),
            ).toHaveCount(4);
            for (const addressLink of await page
                .locator("main address a")
                .all()) {
                expect(
                    (await addressLink.boundingBox())!.height,
                    `${route} address link height at ${viewport.width}px`,
                ).toBeGreaterThanOrEqual(44);
            }
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
                `${route} overflow at ${viewport.width}px`,
            ).toBe(true);

            for (const draft of copy.drafts) {
                const link = page
                    .locator("main")
                    .getByRole("link", { name: draft.action, exact: true });
                await expect(link).toBeVisible();
                const href = (await link.getAttribute("href"))!;
                expect(href).toBe(
                    mailtoHref({ subject: draft.subject, body: draft.body }),
                );
                expect(href).toMatch(/^mailto:info@pyracast\.app\?/u);
                const rawQuery = href.slice(href.indexOf("?") + 1);
                const pairs = rawQuery.split("&");
                expect(pairs.map((p) => p.split("=")[0])).toEqual([
                    "subject",
                    "body",
                ]);
                expect(rawQuery).not.toContain("+");
                const rawSubject = pairs[0]!.slice("subject=".length);
                const rawBody = pairs[1]!.slice("body=".length);
                expect(rawBody).toContain("%0D%0A");
                expect(rawBody.replaceAll("%0D%0A", "")).not.toContain("%0A");
                expect(decodeURIComponent(rawSubject)).toBe(draft.subject);
                expect(decodeURIComponent(rawBody)).toBe(
                    draft.body.replaceAll("\n", "\r\n"),
                );

                const box = (await link.boundingBox())!;
                expect(
                    box.height,
                    `${route} ${draft.id} height at ${viewport.width}px`,
                ).toBeGreaterThanOrEqual(44);
                await link.focus();
                await expect(link).toBeFocused();
            }

            for (const practice of copy.practices) {
                await expect(
                    page
                        .locator("main dt")
                        .getByText(practice.label, { exact: true }),
                ).toBeVisible();
            }
            expect(
                await accessibilityViolations(page),
                `${route} a11y at ${viewport.width}px`,
            ).toEqual([]);
        }
    }

    // Legal terms link in Turkish points to the canonical /tr/iletisim/ route.
    await page.goto("/tr/terms/");
    await expect(
        page.locator("#service").getByRole("link", {
            name: "İletişim ve barındırma bilgileri",
            exact: true,
        }),
    ).toHaveAttribute("href", "/tr/iletisim/");

    // ContactEmail raw HTML markup escapes HTML characters and preserves Cloudflare exclusion.
    expect(
        contactEmailMarkup({
            label: `A & <B> "C" 'D'`,
            subject: "S",
            body: "Line 1\nLine 2",
        }),
    ).toBe(
        `<!--email_off--><a href="mailto:info@pyracast.app?subject=S&amp;body=Line%201%0D%0ALine%202">A &amp; &lt;B&gt; &quot;C&quot; &#39;D&#39;</a><!--/email_off-->`,
    );
});

test("home requirements section links aggregators and portfolios to the same-language contact page", async ({
    page,
}) => {
    for (const [home, label, target] of [
        ["/tr/", "Toplayıcı veya portföy", "/tr/iletisim/"],
        ["/", "Aggregator or portfolio", "/contact/"],
    ] as const) {
        for (const viewport of [
            { width: 390, height: 844 },
            { width: 1440, height: 900 },
        ]) {
            await page.setViewportSize(viewport);
            await page.goto(home);
            const link = page
                .locator("main")
                .getByRole("link", { name: label, exact: true });
            await expect(link).toHaveCount(1);
            await expect(link).toBeVisible();
            await expect(link).toHaveAttribute("href", target);
            const box = (await link.boundingBox())!;
            expect(
                box.height,
                `${home} portfolio link at ${viewport.width}px`,
            ).toBeGreaterThanOrEqual(44);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
                `${home} overflow at ${viewport.width}px`,
            ).toBe(true);
            await link.focus();
            await expect(link).toBeFocused();
        }
        await page
            .locator("main")
            .getByRole("link", { name: label, exact: true })
            .click();
        await expect(page).toHaveURL(target);
    }
});

test("contact copy button copies contactEmail and keeps selectable text on failure; Künye/Imprint holds practices", async ({
    page,
}) => {
    for (const [route, heading, copyBtnName, copiedText, failedText] of [
        [
            "/tr/iletisim/",
            "Künye",
            "E-postayı kopyala",
            "Kopyalandı.",
            "Kopyalanamadı. Adresi seçip kopyalayın.",
        ],
        [
            "/contact/",
            "Imprint",
            "Copy email",
            "Copied.",
            "Could not copy. Select and copy the address.",
        ],
    ] as const) {
        await page.addInitScript(() => {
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
        await page.goto(route);
        await expect(page.locator("#operator h2")).toHaveText(heading);
        const btn = page.getByRole("button", {
            name: copyBtnName,
            exact: true,
        });
        await expect(btn).toBeVisible();
        await btn.click();
        await expect(page.locator('[data-copy-state="copied"]')).toHaveText(
            copiedText,
        );
        const payload = await page.evaluate(() =>
            (
                navigator.clipboard as unknown as { readCopied: () => string }
            ).readCopied(),
        );
        expect(payload).toBe("info@pyracast.app");

        // Failure keeps selectable text
        await page.evaluate(() => {
            Object.defineProperty(navigator, "clipboard", {
                configurable: true,
                value: {
                    writeText: () => Promise.reject(new Error("denied")),
                },
            });
        });
        await btn.click();
        await expect(page.locator('[data-copy-state="failed"]')).toHaveText(
            failedText,
        );
        await expect(
            page.locator('main input[readonly][value="info@pyracast.app"]'),
        ).toBeVisible();
    }
});
