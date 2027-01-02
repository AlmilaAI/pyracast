import { test, expect } from "@playwright/test";
import { languages } from "../src/i18n/language";
import {
    contactEmail,
    publicPages,
    publicPath,
    publicRoute,
    siteOrigin,
} from "../src/lib/public-metadata";
import { validateSecurityTxt } from "./support/security-txt";

test("every public path round-trips through publicRoute", () => {
    for (const language of languages)
        for (const page of publicPages) {
            const path = publicPath(language, page);
            expect(publicRoute(path)).toEqual({ language, page });
            if (path !== "/")
                expect(publicRoute(path.slice(0, -1))).toEqual({
                    language,
                    page,
                });
        }
    for (const path of [
        "/app/",
        "/tr/foo/",
        "/privacy/x/",
        "/en/",
        "/tr/contact/",
        "",
    ])
        expect(publicRoute(path)).toBeUndefined();
});

test("slash-less public paths and /en or legacy contact aliases redirect permanently", async ({
    request,
}) => {
    for (const [path, target] of [
        ["/tr", "/tr/"],
        ["/en", "/"],
        ["/en/", "/"],
        ["/en/?ref=mail", "/?ref=mail"],
        ["/tr/hesapla", "/tr/hesapla/"],
        ["/tr/hesapla?ref=mail", "/tr/hesapla/?ref=mail"],
        ["/privacy", "/privacy/"],
        ["/data-processing", "/data-processing/"],
        ["/tr/iletisim", "/tr/iletisim/"],
        ["/tr/contact", "/tr/iletisim/"],
        ["/tr/contact/", "/tr/iletisim/"],
        [
            "/tr/contact?ref=mail&from=guide",
            "/tr/iletisim/?ref=mail&from=guide",
        ],
        [
            "/tr/contact/?ref=mail&from=guide",
            "/tr/iletisim/?ref=mail&from=guide",
        ],
        ["/tr/terms?ref=mail", "/tr/terms/?ref=mail"],
        ["/.well-known/security.txt/", "/.well-known/security.txt"],
    ] as const) {
        const response = await request.get(path, { maxRedirects: 0 });
        expect(response.status(), path).toBe(308);
        const location = new URL(response.headers().location ?? "", "http://x");
        expect(
            `${location.pathname}${location.search}${location.hash}`,
            path,
        ).toBe(target);
    }

    for (const unredirected of [
        "/tr/oz-tuketim/",
        "/tr/dengesizlik-maliyeti/",
    ]) {
        const response = await request.get(unredirected, { maxRedirects: 0 });
        expect(response.status(), unredirected).toBe(404);
    }
});

test("security.txt is served directly with RFC 9116 fields, revalidating cache, and 60-day expiry guard", async ({
    request,
}) => {
    const path = "/.well-known/security.txt";
    const response = await request.get(path, { maxRedirects: 0 });
    expect(response.status()).toBe(200);
    expect(response.headers()["content-type"]).toBe(
        "text/plain; charset=utf-8",
    );
    expect(response.headers()["cache-control"]).toContain("must-revalidate");
    expect(response.headers()["cache-control"]).not.toContain("no-store");
    expect(response.headers()["x-robots-tag"]).toBeUndefined();
    expect(response.headers()["content-security-policy"]).toBeUndefined();

    const servedAt = response.headers().date;
    expect(servedAt, "HTTP Date header").toBeTruthy();
    const now = new Date(servedAt!);
    expect(Number.isNaN(now.getTime())).toBe(false);
    const body = await response.text();
    const expectedCanonical = `${siteOrigin}${path}`;
    const parsed = validateSecurityTxt(body, {
        now,
        expectedCanonical,
        expectedContact: `mailto:${contactEmail}`,
    });
    expect(new URL(parsed.canonical).pathname).toBe(path);

    // Other .well-known paths stay behind the proxy and are not exempted.
    const unknownWellKnown = await request.get("/.well-known/other", {
        maxRedirects: 0,
    });
    expect(unknownWellKnown.status()).toBe(404);
    expect(unknownWellKnown.headers()["x-robots-tag"]).toBe(
        "noindex, nofollow",
    );

    // Boundary check: 2027-06-30T00:00:00Z crosses the 60-day limit at 2027-05-01T00:00:00Z.
    const fixedBody = [
        `Contact: mailto:${contactEmail}`,
        "Expires: 2027-06-30T00:00:00Z",
        "Preferred-Languages: tr, en",
        `Canonical: ${expectedCanonical}`,
    ].join("\n");
    expect(() =>
        validateSecurityTxt(fixedBody, {
            now: new Date("2027-04-30T23:59:59Z"),
            expectedCanonical,
            expectedContact: `mailto:${contactEmail}`,
        }),
    ).not.toThrow();
    expect(() =>
        validateSecurityTxt(fixedBody, {
            now: new Date("2027-05-01T00:00:00Z"),
            expectedCanonical,
            expectedContact: `mailto:${contactEmail}`,
        }),
    ).toThrow(/Renew web\/public\/\.well-known\/security\.txt/u);

    for (const invalidBody of [
        `Contact: mailto:${contactEmail}\nPreferred-Languages: tr, en\nCanonical: ${expectedCanonical}\n`,
        `${fixedBody}\nExpires: 2027-06-30T00:00:00Z\n`,
        `${fixedBody}\nexpires: 2027-06-30T00:00:00Z\n`,
        `${fixedBody}\nEXPIRES: 2027-06-30T00:00:00Z\n`,
        fixedBody.replace("2027-06-30T00:00:00Z", "2027-02-30T00:00:00Z"),
        fixedBody.replace("2027-06-30T00:00:00Z", "2027-06-30T03:00:00+03:00"),
        fixedBody.replace("2027-06-30T00:00:00Z", "2028-07-01T00:00:00Z"),
        `-----BEGIN PGP SIGNED MESSAGE-----\n${fixedBody}`,
        fixedBody.replace(
            expectedCanonical,
            "https://example.com/.well-known/security.txt",
        ),
    ]) {
        expect(() =>
            validateSecurityTxt(invalidBody, {
                now: new Date("2026-12-30T00:00:00Z"),
                expectedCanonical,
                expectedContact: `mailto:${contactEmail}`,
            }),
        ).toThrow();
    }
});

test("robots.txt welcomes named assistants under the rules of every other crawler", async ({
    request,
}) => {
    const response = await request.get("/robots.txt");
    expect(response.status()).toBe(200);
    expect(response.headers()["content-type"]).toContain("text/plain");
    const [everyone, assistants, sitemap, ...rest] = (await response.text())
        .trim()
        .split("\n\n")
        .map((group) =>
            group.split("\n").filter((line) => !line.startsWith("#")),
        );
    const named = (group: string[]) =>
        group.filter((line) => line.startsWith("User-Agent: "));
    const rules = (group: string[]) =>
        group.filter((line) => !line.startsWith("User-Agent: "));
    expect(rest).toEqual([]);
    expect(named(everyone!)).toEqual(["User-Agent: *"]);
    expect(rules(everyone!)).toEqual([
        "Allow: /",
        "Disallow: /api/",
        "Disallow: /admin/",
        "Disallow: /health/",
    ]);
    expect(rules(assistants!)).toEqual(rules(everyone!));
    expect(named(assistants!)).toEqual(
        expect.arrayContaining([
            "User-Agent: OAI-SearchBot",
            "User-Agent: Google-Extended",
            "User-Agent: __usage_ai-training",
        ]),
    );
    expect(sitemap).toEqual([`Sitemap: ${siteOrigin}/sitemap.xml`]);
});
