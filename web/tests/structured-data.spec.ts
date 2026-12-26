import { createRequire } from "node:module";
import { expect, test } from "@playwright/test";
import { renderToStaticMarkup } from "react-dom/server";

const load = createRequire(__filename);

async function renderStructuredData(data: object, nonce = "nonce-1") {
    const headersPath = load.resolve("next/headers");
    const modulePath = load.resolve(
        "../src/features/public-site/structured-data",
    );
    const previous = load.cache[headersPath];
    delete load.cache[modulePath];
    load.cache[headersPath] = {
        id: headersPath,
        filename: headersPath,
        loaded: true,
        exports: {
            headers: () => Promise.resolve(new Headers({ "x-nonce": nonce })),
        },
    } as NodeModule;
    try {
        const { StructuredData } = load(
            modulePath,
        ) as typeof import("../src/features/public-site/structured-data");
        return renderToStaticMarkup(await StructuredData({ data }));
    } finally {
        delete load.cache[modulePath];
        if (previous) load.cache[headersPath] = previous;
        else delete load.cache[headersPath];
    }
}

test("StructuredData escapes < as \\u003c in JSON-LD", async () => {
    const html = await renderStructuredData({
        "@type": "Article",
        headline: "</script><img onerror=1><!--",
    });
    expect(html).toContain('nonce="nonce-1"');
    const body = html.match(
        /^<script type="application\/ld\+json" nonce="nonce-1">(.*)<\/script>$/,
    )?.[1];
    expect(body).toBeDefined();
    expect(body).not.toContain("<");
    expect(body).toContain("\\u003c/script>\\u003cimg onerror=1>\\u003c!--");
    expect(JSON.parse(body!)).toEqual({
        "@context": "https://schema.org",
        "@type": "Article",
        headline: "</script><img onerror=1><!--",
    });
});
