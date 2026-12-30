import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import budget from "../bundle-budget.json";
import { gzipBytes } from "../testing/bundle-budget";
import {
    QUICK_TEST_CASES,
    SAMPLE_CAVEAT,
    SAMPLE_HOURS,
    SAMPLE_PLAN_COLUMN,
    SAMPLE_PLANT,
    SAMPLE_XLSX_PATH,
    buildPlanColumn,
    validatePastedColumn,
} from "../src/features/public-site/instruments/forecast-file/model";
import {
    forecastFileDescription,
    forecastFilePath,
    forecastFileTitle,
    forecastFileUpdated,
} from "../src/lib/forecast-file-metadata";
import { roundedEnergy } from "../src/lib/format/number";
import { signUpPath } from "../src/lib/sign-up-path";

async function inspectLayoutPolish(page: Page) {
    return page.evaluate(() => {
        const table = document.querySelector<HTMLTableElement>(
            '[data-testid="sample-forecast-table"]',
        )!;
        const wrap = table.parentElement!;
        const caption = table.querySelector("caption")!;
        const wrapRect = wrap.getBoundingClientRect();
        const tableRect = table.getBoundingClientRect();
        const captionRect = caption.getBoundingClientRect();

        const cards = [
            ...document.querySelectorAll<HTMLAnchorElement>(
                "#ilgili-rehberler a",
            ),
        ];
        const cardStyles = cards.map((card) => {
            const strong = card.querySelector("strong")!;
            const desc = card.querySelector(":scope > span")!;
            return {
                cardLine: getComputedStyle(card).textDecorationLine,
                descLine: getComputedStyle(desc).textDecorationLine,
                strongLine: getComputedStyle(strong).textDecorationLine,
            };
        });

        const orphanArrows: string[] = [];
        for (const card of cards) {
            const strong = card.querySelector("strong")!;
            const arrow = card.querySelector("b");
            if (!arrow || !arrow.textContent?.includes("→")) {
                orphanArrows.push(`missing-arrow:${strong.textContent}`);
                continue;
            }
            const arrowRect = arrow.getBoundingClientRect();
            const strongRect = strong.getBoundingClientRect();
            if (arrowRect.left < strongRect.right - 2) {
                orphanArrows.push(strong.textContent?.trim() ?? "");
            }
        }

        // Verify the middot ("·") shares the same line as the following date characters
        // (never stranded trailing on the preceding line).
        const heading = document.querySelector<HTMLHeadingElement>(
            "#tahmin-dosyasi-testi h2",
        )!;
        const headingWalker = document.createTreeWalker(
            heading,
            NodeFilter.SHOW_TEXT,
        );
        const headingNodes: Text[] = [];
        while (headingWalker.nextNode()) {
            headingNodes.push(headingWalker.currentNode as Text);
        }
        let dotRect: DOMRect | null = null;
        let dateFirstRect: DOMRect | null = null;
        let dateLastRect: DOMRect | null = null;
        let seenDot = false;
        for (const node of headingNodes) {
            for (let i = 0; i < node.data.length; i++) {
                const ch = node.data[i]!;
                if (!seenDot) {
                    if (ch === "·") {
                        const r = document.createRange();
                        r.setStart(node, i);
                        r.setEnd(node, i + 1);
                        dotRect = r.getBoundingClientRect();
                        seenDot = true;
                    }
                    continue;
                }
                if (!/\s/.test(ch)) {
                    const r = document.createRange();
                    r.setStart(node, i);
                    r.setEnd(node, i + 1);
                    const rect = r.getBoundingClientRect();
                    dateFirstRect ??= rect;
                    dateLastRect = rect;
                }
            }
        }
        const middotAttachedToDate = Boolean(
            dotRect &&
            dateFirstRect &&
            dateLastRect &&
            Math.abs(dotRect.top - dateFirstRect.top) <= 2 &&
            Math.abs(dateFirstRect.top - dateLastRect.top) <= 2,
        );

        // Verify every middot ("·") inside the sample table caption stays on the same line
        // as the immediately following non-space character (never stranded at a line end).
        const captionWalker = document.createTreeWalker(
            caption,
            NodeFilter.SHOW_TEXT,
        );
        const captionNodes: Text[] = [];
        while (captionWalker.nextNode()) {
            captionNodes.push(captionWalker.currentNode as Text);
        }
        let captionMiddotCount = 0;
        let captionMiddotsAttached = true;
        for (let nIdx = 0; nIdx < captionNodes.length; nIdx++) {
            const node = captionNodes[nIdx]!;
            for (let i = 0; i < node.data.length; i++) {
                if (node.data[i] !== "·") continue;
                captionMiddotCount++;
                const dotRange = document.createRange();
                dotRange.setStart(node, i);
                dotRange.setEnd(node, i + 1);
                const cDotRect = dotRange.getBoundingClientRect();
                let nextRect: DOMRect | null = null;
                for (let k = nIdx; k < captionNodes.length && !nextRect; k++) {
                    const nextNode = captionNodes[k]!;
                    const start = k === nIdx ? i + 1 : 0;
                    for (let j = start; j < nextNode.data.length; j++) {
                        if (!/\s/.test(nextNode.data[j]!)) {
                            const r = document.createRange();
                            r.setStart(nextNode, j);
                            r.setEnd(nextNode, j + 1);
                            nextRect = r.getBoundingClientRect();
                            break;
                        }
                    }
                }
                if (!nextRect || Math.abs(cDotRect.top - nextRect.top) > 2) {
                    captionMiddotsAttached = false;
                }
            }
        }

        return {
            tableFitsWrap:
                table.scrollWidth <= wrap.clientWidth + 1 &&
                tableRect.right <= wrapRect.right + 1,
            captionFitsWrap:
                captionRect.left >= wrapRect.left - 1 &&
                captionRect.right <= wrapRect.right + 1,
            cardCount: cards.length,
            cardStyles,
            orphanArrows,
            middotAttachedToDate,
            captionMiddotsAttached:
                captionMiddotCount > 0 && captionMiddotsAttached,
        };
    });
}

test("model enforces planColumn contract and diagnoses every paste-back failure mode", () => {
    // 24-hour copy column matches planColumn() contract and refuses missing sunlit hours.
    const lines = SAMPLE_PLAN_COLUMN.split("\n");
    expect(lines).toHaveLength(24);
    expect(lines[0]).toBe("0,000");
    expect(lines[7]).toBe("1,234");
    expect(lines[10]).toBe("5,729");
    expect(lines[23]).toBe("0,000");

    const missingSunlit = SAMPLE_HOURS.map((hour) =>
        hour.hour === 10 ? { ...hour, energyMwh: null } : hour,
    );
    expect(buildPlanColumn(missingSunlit)).toBeNull();

    // Missing night hour (sunlit=false) still produces 0,000 just like day-forecast.ts.
    const missingNight = SAMPLE_HOURS.map((hour) =>
        hour.hour === 2 ? { ...hour, energyMwh: null } : hour,
    );
    expect(buildPlanColumn(missingNight)?.split("\n")[2]).toBe("0,000");

    // Exact 24/24 round-trip match clarifies explicitly that the sample forecast column matched.
    const exact = validatePastedColumn(`${SAMPLE_PLAN_COLUMN}\r\n`);
    expect(exact.status).toBe("exact");
    expect(exact.primaryIssue).toBe("exact");
    expect(exact.matchedCount).toBe(24);
    expect(exact.headline).toContain("Örnek tahmin sütunu");
    expect(exact.needsLocaleConfirmation).toBe(false);
    expect(exact.diffs).toEqual([]);

    // Single-row decimal swap (10:00 = 5.729) cites exact hour & triggers locale confirmation.
    const singleDot = validatePastedColumn(QUICK_TEST_CASES.decimalSwap);
    expect(singleDot.primaryIssue).toBe("decimal_separator");
    expect(singleDot.matchedCount).toBe(23);
    expect(singleDot.needsLocaleConfirmation).toBe(true);
    expect(singleDot.detail).toContain("24 saatin 23'ü eşleşti");
    expect(singleDot.detail).toContain("10:00");
    expect(singleDot.detail).toContain("5,729 MWh");
    expect(singleDot.detail).toContain("5.729 MWh");

    // Full English dot column (0.000..5.729) also flags separator mismatch & locale prompt.
    const allDots = SAMPLE_PLAN_COLUMN.replaceAll(",", ".");
    const allDotsAuto = validatePastedColumn(allDots, "auto");
    expect(allDotsAuto.primaryIssue).toBe("decimal_separator");
    expect(allDotsAuto.needsLocaleConfirmation).toBe(true);
    expect(allDotsAuto.diffs).toHaveLength(24);

    // Ambiguous 1.234 resolved under TR Excel -> 1,000x thousands error; under EN Excel -> decimal dot warning.
    const allDotsTr = validatePastedColumn(allDots, "tr");
    expect(allDotsTr.primaryIssue).toBe("scaling_1000x");
    const allDotsEn = validatePastedColumn(allDots, "en");
    expect(allDotsEn.primaryIssue).toBe("decimal_separator");
    expect(allDotsEn.needsLocaleConfirmation).toBe(false);

    // Ambiguous 1,234 without any 0,xxx decimal proof prompts locale confirmation.
    const ambiguousCommaOnly = SAMPLE_HOURS.map((h) => {
        if (h.energyMwh === 0) return "0";
        if (h.energyMwh! < 1) return h.formattedTr;
        return h.formattedTr;
    });
    const noZeroDecimalComma = ambiguousCommaOnly.map((v, idx) =>
        idx === 6 || idx === 19 ? "0" : v,
    );
    const commaAmbiguous = validatePastedColumn(
        noZeroDecimalComma.join("\n"),
        "auto",
        SAMPLE_HOURS.map((h) =>
            h.hour === 6 || h.hour === 19
                ? { ...h, energyMwh: 0, formattedTr: "0,000" }
                : h,
        ),
    );
    expect(commaAmbiguous.needsLocaleConfirmation).toBe(true);
    expect(commaAmbiguous.primaryIssue).toBe("ambiguous_locale");

    // 1-row shift down (+1: 08:00 value in 09:00 row) and up (-1: 08:00 value in 07:00 row).
    const shiftDown = validatePastedColumn(QUICK_TEST_CASES.rowShift);
    expect(shiftDown.primaryIssue).toBe("row_shift");
    expect(shiftDown.shiftDirection).toBe(1);
    expect(shiftDown.detail).toContain("08:00");
    expect(shiftDown.detail).toContain("09:00");

    const shiftUpText = [
        ...SAMPLE_HOURS.slice(1).map((h) => h.formattedTr),
        "0,000",
    ].join("\n");
    const shiftUp = validatePastedColumn(shiftUpText);
    expect(shiftUp.primaryIssue).toBe("row_shift");
    expect(shiftUp.shiftDirection).toBe(-1);
    expect(shiftUp.detail).toContain("07:00");

    // 1,000x scaling error (MWh/kWh).
    const scaled = validatePastedColumn(QUICK_TEST_CASES.scaling1000x);
    expect(scaled.primaryIssue).toBe("scaling_1000x");
    expect(scaled.detail).toContain("10:00");
    expect(scaled.detail).toContain("1.000 katı");

    // 0.1 MWh GÖP rounding drift.
    const rounded = validatePastedColumn(QUICK_TEST_CASES.rounding01);
    expect(rounded.status).toBe("rounding");
    expect(rounded.primaryIssue).toBe("rounding_drift");
    expect(rounded.roundingStep).toBe(0.1);
    expect(rounded.detail).toContain("5,729 MWh");
    expect(rounded.detail).toContain("5,7 MWh");

    // Optional single header row pasted above 24 numeric rows.
    const withHeader = validatePastedColumn(
        `Tahmin (MWh)\n${SAMPLE_PLAN_COLUMN}`,
    );
    expect(withHeader.status).toBe("mismatch");
    expect(withHeader.primaryIssue).toBe("header_row");
    expect(withHeader.headerRowDetected).toBe("Tahmin (MWh)");
    expect(withHeader.matchedCount).toBe(24);

    // Row count mismatch (missing rows, extra rows, and 14 sunlit Excel rows).
    const missingRow = validatePastedColumn(lines.slice(0, 23).join("\n"));
    expect(missingRow.primaryIssue).toBe("row_count");
    expect(missingRow.rowCount).toBe(23);
    expect(missingRow.headline).toContain("1 satır eksik");

    const extraRows = validatePastedColumn(
        [...lines, "0,000", "0,000"].join("\n"),
    );
    expect(extraRows.primaryIssue).toBe("row_count");
    expect(extraRows.rowCount).toBe(26);
    expect(extraRows.headline).toContain("2 fazla satır");

    const sunlitOnly = validatePastedColumn(
        SAMPLE_HOURS.filter((h) => h.sunlit)
            .map((h) => h.formattedTr)
            .join("\n"),
    );
    expect(sunlitOnly.primaryIssue).toBe("row_count");
    expect(sunlitOnly.detail).toContain("06:00–19:00");

    // Blank cell, non-numeric cell, and negative production.
    const withBlank = validatePastedColumn(
        lines.map((line, idx) => (idx === 10 ? "" : line)).join("\n"),
    );
    expect(withBlank.primaryIssue).toBe("invalid_cell");
    expect(withBlank.detail).toContain("10:00");

    const withText = validatePastedColumn(
        lines.map((line, idx) => (idx === 10 ? "#DEĞER!" : line)).join("\n"),
    );
    expect(withText.primaryIssue).toBe("invalid_cell");
    expect(withText.detail).toContain("#DEĞER!");

    const withNegative = validatePastedColumn(
        lines.map((line, idx) => (idx === 10 ? "-5,729" : line)).join("\n"),
    );
    expect(withNegative.primaryIssue).toBe("negative_value");
    expect(withNegative.detail).toContain("10:00");

    // Multi-column TSV paste extracts the MWh column cleanly and reports the exact 1-based column compared.
    const tsv = SAMPLE_HOURS.map((h) => `${h.clock}\t${h.formattedTr}`).join(
        "\n",
    );
    const tsvResult = validatePastedColumn(tsv);
    expect(tsvResult.status).toBe("exact");
    expect(tsvResult.multiColumnExtracted).toBe(true);
    expect(tsvResult.comparedColumn).toBe(2);
    expect(tsvResult.skippedRightColumns).toBe(0);
    expect(tsvResult.headline).toContain("2. sütun");
    expect(tsvResult.headline).toContain("örnek tahmin");

    // 24 zeros in column 1 + sample forecast in column 2 must name column 2 and state other columns were not compared.
    const zerosAndSample = SAMPLE_HOURS.map(
        (h) => `0,000\t${h.formattedTr}`,
    ).join("\n");
    const zerosResult = validatePastedColumn(zerosAndSample);
    expect(zerosResult.status).toBe("exact");
    expect(zerosResult.multiColumnExtracted).toBe(true);
    expect(zerosResult.comparedColumn).toBe(2);
    expect(zerosResult.skippedRightColumns).toBe(0);
    expect(zerosResult.headline).toContain("2. sütun");
    expect(zerosResult.headline).toContain("örnek tahmin");
    expect(zerosResult.detail).toContain("Diğer sütunlar karşılaştırılmadı");

    // Sample forecast + broken rightmost column (#DEĞER!) must NOT claim the last column matched; it must name column 1 and warn about the skipped right column.
    const samplePlusBroken = SAMPLE_HOURS.map(
        (h) => `${h.formattedTr}\t#DEĞER!`,
    ).join("\n");
    const brokenRightResult = validatePastedColumn(samplePlusBroken);
    expect(brokenRightResult.status).toBe("exact");
    expect(brokenRightResult.multiColumnExtracted).toBe(true);
    expect(brokenRightResult.comparedColumn).toBe(1);
    expect(brokenRightResult.skippedRightColumns).toBe(1);
    expect(brokenRightResult.headline).toContain("1. sütun");
    expect(brokenRightResult.headline).toContain("sağdaki 1");
    expect(brokenRightResult.headline).not.toContain("Son sütun");
    expect(brokenRightResult.detail).toContain("sağındaki 1");

    // Zeros + sample forecast + broken rightmost column (#DEĞER!) must name column 2 and warn about the skipped right column.
    const zerosSampleBroken = SAMPLE_HOURS.map(
        (h) => `0,000\t${h.formattedTr}\t#DEĞER!`,
    ).join("\n");
    const threeColBroken = validatePastedColumn(zerosSampleBroken);
    expect(threeColBroken.status).toBe("exact");
    expect(threeColBroken.multiColumnExtracted).toBe(true);
    expect(threeColBroken.comparedColumn).toBe(2);
    expect(threeColBroken.skippedRightColumns).toBe(1);
    expect(threeColBroken.headline).toContain("2. sütun");
    expect(threeColBroken.headline).toContain("sağdaki 1");
    expect(threeColBroken.headline).not.toContain("Son sütun");

    // P1 regression: kWh unit suffix must NEVER validate as exact.
    const kwhSuffix = validatePastedColumn(
        lines.map((line, idx) => (idx === 7 ? "1,234 kWh" : line)).join("\n"),
    );
    expect(kwhSuffix.status).toBe("mismatch");
    expect(kwhSuffix.primaryIssue).toBe("scaling_1000x");
    expect(kwhSuffix.detail).toContain("07:00");
    expect(kwhSuffix.detail).toContain("1,234 kWh");

    // P1 regression: TSV with blank cell in value column must not fall back to left column.
    const tsvMissingTarget = SAMPLE_HOURS.map((h) =>
        h.hour === 10
            ? `${h.clock}\t${h.formattedTr}\t`
            : `${h.clock}\t0,000\t${h.formattedTr}`,
    ).join("\n");
    const tsvBlank = validatePastedColumn(tsvMissingTarget);
    expect(tsvBlank.status).toBe("mismatch");
    expect(tsvBlank.primaryIssue).toBe("invalid_cell");
    expect(tsvBlank.detail).toContain("10:00");

    // P1 regression: TSV with shifted clock labels must be flagged even if numbers align.
    const tsvShiftedClocks = SAMPLE_HOURS.map(
        (h) =>
            `${String((h.hour + 1) % 24).padStart(2, "0")}:00\t${h.formattedTr}`,
    ).join("\n");
    const tsvClockShift = validatePastedColumn(tsvShiftedClocks);
    expect(tsvClockShift.status).toBe("mismatch");
    expect(tsvClockShift.primaryIssue).toBe("row_shift");

    // P2 regression: exact match refuses both 5,7295 and 0,3845 and uniform +0,00049 drift.
    for (const [hourIdx, drifted] of [
        [10, "5,7295"],
        [6, "0,3845"],
    ] as const) {
        const res = validatePastedColumn(
            lines
                .map((line, idx) => (idx === hourIdx ? drifted : line))
                .join("\n"),
        );
        expect(res.status, drifted).toBe("mismatch");
        expect(res.primaryIssue, drifted).toBe("value_mismatch");
    }
    const uniformDrift = validatePastedColumn(
        SAMPLE_HOURS.map((h) =>
            ((h.energyMwh ?? 0) + 0.00049).toFixed(5).replace(".", ","),
        ).join("\n"),
    );
    expect(uniformDrift.status).toBe("mismatch");

    // P2 regression: row-shift diagnosis cites an actually matching shifted hour (never a corrupted row).
    const shiftedCorrupt09 = QUICK_TEST_CASES.rowShift
        .split("\n")
        .map((line, idx) => (idx === 9 ? "99,000" : line))
        .join("\n");
    const shiftCorruptResult = validatePastedColumn(shiftedCorrupt09);
    expect(shiftCorruptResult.primaryIssue).toBe("row_shift");
    expect(shiftCorruptResult.detail).not.toContain("09:00 satırında");
    expect(shiftCorruptResult.detail).toContain("06:00 değeri");
    expect(shiftCorruptResult.detail).toContain("07:00 satırında");
});

test("route serves valid redirects, sitemap, static .xlsx (200), SEO metadata and SSR without JS", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/tr/hesapla/tahmin-dosyasi", {
        maxRedirects: 0,
    });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        forecastFilePath,
    );

    const switchEn = await request.get(`${forecastFilePath}?language=en`, {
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
                `<loc>https://pyracast.app${forecastFilePath}</loc>`,
            ),
        );
    expect(entry).toContain(`<lastmod>${forecastFileUpdated}</lastmod>`);

    // Static pre-generated .xlsx downloads cleanly (200) with ZIP/OOXML signature.
    const xlsxRes = await request.get(SAMPLE_XLSX_PATH);
    expect(xlsxRes.status()).toBe(200);
    expect(xlsxRes.headers()["x-robots-tag"]).toBeUndefined();
    const xlsxBody = await xlsxRes.body();
    expect(xlsxBody.subarray(0, 2).toString("ascii")).toBe("PK");
    expect(xlsxBody.length).toBeGreaterThan(2000);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();
        const response = await page.goto(forecastFilePath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        const body = await response!.text();
        expect(gzipBytes(body)).toBeLessThanOrEqual(
            budget.instruments.htmlGzip,
        );
        expect(body).not.toContain("30 gün");

        await expect(page).toHaveTitle(`${forecastFileTitle} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${forecastFilePath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            forecastFileDescription,
        );

        const table = page.getByTestId("sample-forecast-table");
        await expect(table.locator("tbody tr")).toHaveCount(24);
        await expect(table).toContainText("5,729");
        await expect(table).toContainText("1,234");
        await expect(table).toContainText(
            `${SAMPLE_PLANT.dailyTotalLabelTr} MWh`,
        );
        await expect(page.getByTestId("synthetic-caveat")).toHaveText(
            SAMPLE_CAVEAT,
        );
        await expect(
            page.getByRole("link", { name: "Örnek Excel'i indir" }),
        ).toHaveAttribute("href", SAMPLE_XLSX_PATH);
        await expect(
            page.locator(`main a[href="${signUpPath("tr")}"]:visible`).first(),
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

test("the Excel sample reports one match count and labels local time at the table", async ({
    page,
}) => {
    await page.goto(forecastFilePath);
    await page.getByRole("button", { name: "Doğru örnek" }).click();
    const verdict = page.getByTestId("paste-verdict");
    await expect(verdict).toHaveAttribute("data-status", "exact");
    expect.soft((await verdict.innerText()).match(/24\/24/g)).toHaveLength(1);
    await expect(page.locator("#sample-table-caption")).toContainText(
        "Türkiye saati",
    );
    expect
        .soft((await page.locator("main").innerText()).match(/Türkiye saati/g))
        .toHaveLength(1);
    await expect(page.locator("main h1")).toHaveText(
        "Excel'de 24 saatlik tahmin sütununu deneyin",
    );
});

test("copy feedback is available from the start and stays beside the refused link button", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(forecastFilePath);
    for (const name of ["Sütun kopyalama durumu", "Bağlantı paylaşım durumu"]) {
        await expect.soft(page.getByRole("status", { name })).toHaveCount(1);
    }
    await page.evaluate(() =>
        Object.defineProperty(navigator, "clipboard", { value: undefined }),
    );
    const button = page.getByRole("button", { name: "Bağlantıyı kopyala" });
    await button.click();
    const status = page.getByRole("status", {
        name: "Bağlantı paylaşım durumu",
    });
    await expect(status).toContainText("Bağlantı kopyalanamadı.");
    const box = (await button.boundingBox())!;
    expect
        .soft(Math.abs((await status.boundingBox())!.y - box.y))
        .toBeLessThanOrEqual(box.height + 12);
    await expect(status).toHaveText(
        "Bağlantı kopyalanamadı. Adres çubuğundan kopyalayın.",
    );
    await expect(status).toBeInViewport({ ratio: 1 });
});

test("the plan hours link follows the verdict on the first screen", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(forecastFilePath);
    const link = page.locator(
        '#tahmin-dosyasi-testi a[href="/tr/rehber/kgup/"]',
    );
    const verdict = (await page.getByTestId("paste-verdict").boundingBox())!;
    const gap = (await link.boundingBox())!.y - verdict.y - verdict.height;
    expect(gap).toBeGreaterThanOrEqual(0);
    expect(gap).toBeLessThanOrEqual(16);
    await expect(link).toHaveAccessibleName(
        /Üretim planı saatlerini kontrol edin/,
    );
    await expect(link).toBeInViewport({ ratio: 1 });
});

test("interactive desktop flow validates copy, fallback, clean share URL, all paste cases with zero network requests, zero CSP/axe issues", async ({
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
    await page.goto(forecastFilePath);
    await expect(
        page.getByRole("button", { name: "24 saati kopyala" }),
    ).toBeEnabled();

    // 1. Copy 24-hour column twice (verifying exact output and repeated announcement path).
    await page.getByRole("button", { name: "24 saati kopyala" }).click();
    const copyStatus = page.getByRole("status", {
        name: "Sütun kopyalama durumu",
    });
    await expect(copyStatus).toContainText("24 saatlik sütun kopyalandı.");
    await page.getByRole("button", { name: "24 saati kopyala" }).click();
    await expect(copyStatus).toContainText("24 saatlik sütun kopyalandı.");
    const copiedColumn = await page.evaluate(() =>
        (
            navigator.clipboard as unknown as { readCopied: () => string }
        ).readCopied(),
    );
    expect(copiedColumn).toBe(SAMPLE_PLAN_COLUMN);

    // Track EVERY network request during paste-back interactions -> must stay strictly 0!
    const pasteRequests: string[] = [];
    const recordRequest = (req: { url: () => string }) => {
        pasteRequests.push(req.url());
    };
    page.on("request", recordRequest);

    const textarea = page.getByRole("textbox", {
        name: "Excel'den geri yapıştırın (24 saat, MWh)",
    });
    const verdict = page.getByRole("status", {
        name: "Yapıştırma doğrulama sonucu",
    });

    // 2. Exact round-trip match clarifies explicitly that the sample forecast column matched.
    await textarea.fill(SAMPLE_PLAN_COLUMN);
    await expect(verdict).toHaveAttribute("data-status", "exact");
    await expect(verdict).toContainText(
        "Örnek tahmin sütunu 24/24 bire bir eşleşti",
    );

    // 2b. Two-column paste (24 zeros in col 1 + sample forecast in col 2) names column 2 explicitly.
    const zerosAndSample = SAMPLE_HOURS.map(
        (h) => `0,000\t${h.formattedTr}`,
    ).join("\n");
    await textarea.fill(zerosAndSample);
    await expect(verdict).toHaveAttribute("data-status", "exact");
    await expect(verdict).toContainText(
        "2. sütun örnek tahmin sütunuyla 24/24 eşleşti",
    );
    await expect(verdict).toContainText("Diğer sütunlar karşılaştırılmadı");
    await expect(verdict).toContainText("yalnız 2. sütundaki MWh");

    // 2c. Sample forecast + broken rightmost #DEĞER! column warns that column 1 was compared and 1 non-numeric right column was skipped.
    const samplePlusBroken = SAMPLE_HOURS.map(
        (h) => `${h.formattedTr}\t#DEĞER!`,
    ).join("\n");
    await textarea.fill(samplePlusBroken);
    await expect(verdict).toHaveAttribute("data-status", "exact");
    await expect(verdict).toContainText("1. sütun örnek tahmin sütunuyla");
    await expect(verdict).toContainText("sağdaki 1 sayısal olmayan sütun");
    await expect(verdict).toContainText(
        "sağındaki 1 dolu ancak sayısal olmayan",
    );

    // 3. Single-row comma/dot swap via quick-case button + explicit locale confirmation.
    await page.getByRole("button", { name: "Ondalık hatası" }).click();
    await expect(verdict).toHaveAttribute("data-issue", "decimal_separator");
    await expect(verdict).toContainText("24 saatin 23'ü eşleşti");
    await expect(verdict).toContainText("10:00");
    await expect(verdict).toContainText("5,729 MWh");
    await expect(verdict).toContainText("5.729 MWh");
    await expect(page.getByTestId("locale-confirmation")).toBeVisible();

    // 4. Ambiguous 1.234 locale prompt -> confirm TR Excel (1,000x) vs EN Excel (decimal dot).
    const allDots = SAMPLE_PLAN_COLUMN.replaceAll(",", ".");
    await textarea.fill(allDots);
    const localeBox = page.getByTestId("locale-confirmation");
    await expect(localeBox).toBeVisible();
    await expect(localeBox).toContainText("1.234");
    await page
        .getByRole("button", {
            name: "Türkçe Excel (nokta = binlik, virgül = ondalık)",
        })
        .click();
    await expect(verdict).toHaveAttribute("data-issue", "scaling_1000x");
    await page
        .getByRole("button", {
            name: "İngilizce Excel (nokta = ondalık, virgül = binlik)",
        })
        .click();
    await expect(verdict).toHaveAttribute("data-issue", "decimal_separator");

    // 5. 1-row shift.
    await page.getByRole("button", { name: "1 satır kayma" }).click();
    await expect(verdict).toHaveAttribute("data-issue", "row_shift");
    await expect(verdict).toContainText("08:00");
    await expect(verdict).toContainText("09:00");

    // 6. 1,000x scaling.
    await page.getByRole("button", { name: "1.000× birim hatası" }).click();
    await expect(verdict).toHaveAttribute("data-issue", "scaling_1000x");

    // 7. 0.1 MWh rounding drift.
    await page.getByRole("button", { name: "0,1 MWh yuvarlama" }).click();
    await expect(verdict).toHaveAttribute("data-issue", "rounding_drift");
    await expect(verdict).toHaveAttribute("data-status", "rounding");

    // 8. Header row paste (25 lines).
    await textarea.fill(`Tahmin (MWh)\n${SAMPLE_PLAN_COLUMN}`);
    await expect(verdict).toHaveAttribute("data-issue", "header_row");

    // 9. Row count mismatch (23 lines).
    await textarea.fill(SAMPLE_PLAN_COLUMN.split("\n").slice(0, 23).join("\n"));
    await expect(verdict).toHaveAttribute("data-issue", "row_count");
    await expect(verdict).toContainText("23 satır yapıştırıldı");

    // Share link copies ONLY the clean canonical URL (zero user paste data in URL or storage).
    await page.getByRole("button", { name: "Bağlantıyı kopyala" }).click();
    const shareStatus = page.getByRole("status", {
        name: "Bağlantı paylaşım durumu",
    });
    await expect(shareStatus).toContainText("Sayfa bağlantısı kopyalandı");
    await page.getByRole("button", { name: "Bağlantıyı kopyala" }).click();
    await expect(shareStatus).toContainText("Sayfa bağlantısı kopyalandı");
    const sharedUrl = await page.evaluate(() =>
        (
            navigator.clipboard as unknown as { readCopied: () => string }
        ).readCopied(),
    );
    expect(new URL(sharedUrl).pathname).toBe(forecastFilePath);
    expect(new URL(sharedUrl).search).toBe("");
    expect(new URL(sharedUrl).hash).toBe("");
    expect(await page.evaluate(() => localStorage.length)).toBe(0);

    page.off("request", recordRequest);
    expect(pasteRequests).toEqual([]);

    // Clipboard denial fallback reveals selectable read-only textarea with all 24 lines.
    await page.evaluate(() => {
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: () => Promise.reject(new Error("denied")),
            },
        });
    });
    await page.getByRole("button", { name: "24 saati kopyala" }).click();
    await expect(copyStatus).toContainText("Kopyalanamadı.");
    const manualArea = page.getByRole("textbox", {
        name: "Kopyalanacak 24 saatlik tahmin sütunu",
    });
    await expect(manualArea).toBeVisible();
    await expect(manualArea).toHaveValue(SAMPLE_PLAN_COLUMN);
    await manualArea.focus();

    await page.getByRole("button", { name: "Bağlantıyı kopyala" }).click();
    await expect(shareStatus).toContainText("Bağlantı kopyalanamadı.");

    // Desktop layout polish: table & caption unclipped, related-card descriptions not underlined,
    // arrows never orphaned on their own line, and left card title middot stays attached to date.
    const desktopLayout = await inspectLayoutPolish(page);
    expect(desktopLayout.tableFitsWrap).toBe(true);
    expect(desktopLayout.captionFitsWrap).toBe(true);
    expect(desktopLayout.cardCount).toBe(3);
    for (const style of desktopLayout.cardStyles) {
        expect(style.cardLine).toBe("none");
        expect(style.descLine).toBe("none");
        expect(style.strongLine).toBe("underline");
    }
    expect(desktopLayout.orphanArrows).toEqual([]);
    expect(desktopLayout.middotAttachedToDate).toBe(true);
    expect(desktopLayout.captionMiddotsAttached).toBe(true);

    // Zero CSP violations, zero horizontal overflow, zero axe violations at 1440x900.
    const cspViolations = await page.evaluate(
        () => (window as unknown as { __csp: string[] }).__csp,
    );
    expect(cspViolations).toEqual([]);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("browser paste-back validator exercises all edge cases, TSV columns, units, rounding and reset paths", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(forecastFilePath);
    await expect(
        page.getByRole("button", { name: "Doğru örnek" }),
    ).toBeEnabled();

    const textarea = page.getByRole("textbox", {
        name: "Excel'den geri yapıştırın (24 saat, MWh)",
    });
    const verdict = page.getByRole("status", {
        name: "Yapıştırma doğrulama sonucu",
    });
    const lines = SAMPLE_PLAN_COLUMN.split("\n");

    // Quick-case exact button and clear button.
    await page.getByRole("button", { name: "Doğru örnek" }).click();
    await expect(verdict).toHaveAttribute("data-status", "exact");
    await page.getByRole("button", { name: "Temizle" }).click();
    await expect(verdict).toHaveAttribute("data-status", "empty");

    // Blank cell, non-numeric cell, and bare unit cell.
    await textarea.fill(
        lines
            .map((line, idx) =>
                idx === 10
                    ? ""
                    : idx === 11
                      ? "#DEĞER!"
                      : idx === 12
                        ? "MWh"
                        : line,
            )
            .join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "invalid_cell");
    await expect(page.getByTestId("paste-diff-table")).toContainText("(boş)");

    // Negative production value.
    await textarea.fill(
        lines.map((line, idx) => (idx === 10 ? "-5,729" : line)).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "negative_value");

    // kWh suffix rejected cleanly.
    await textarea.fill(
        lines.map((line, idx) => (idx === 7 ? "1,234 kWh" : line)).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "scaling_1000x");
    await expect(verdict).toContainText("1,234 kWh");

    // Valid TSV shows multi-column extraction note.
    await textarea.fill(
        SAMPLE_HOURS.map((h) => `${h.clock}\t${h.formattedTr}`).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-status", "exact");
    await expect(verdict).toContainText("Çok sütunlu tablo algılandı");

    // TSV with blank value column does not borrow left column.
    await textarea.fill(
        SAMPLE_HOURS.map((h) =>
            h.hour === 10
                ? `${h.clock}\t${h.formattedTr}\t`
                : `${h.clock}\t0,000\t${h.formattedTr}`,
        ).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "invalid_cell");

    // TSV with shifted clock labels and TSV with single wrong clock label.
    await textarea.fill(
        SAMPLE_HOURS.map(
            (h) =>
                `${String((h.hour + 1) % 24).padStart(2, "0")}:00\t${h.formattedTr}`,
        ).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "row_shift");

    await textarea.fill(
        SAMPLE_HOURS.map((h) =>
            h.hour === 0
                ? `05:00\t${h.formattedTr}`
                : `${h.clock}\t${h.formattedTr}`,
        ).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "value_mismatch");

    // Upward 1-row shift (-1).
    await textarea.fill(
        [...SAMPLE_HOURS.slice(1).map((h) => h.formattedTr), "0,000"].join(
            "\n",
        ),
    );
    await expect(verdict).toHaveAttribute("data-issue", "row_shift");
    await expect(verdict).toContainText("1 satır yukarı kayma");

    // Scaled down (÷1000).
    await textarea.fill(
        SAMPLE_HOURS.map((h) =>
            ((h.energyMwh ?? 0) / 1000).toFixed(6).replace(".", ","),
        ).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "scaling_1000x");
    await expect(verdict).toContainText("binde biri");

    // 0.01 MWh (2-decimal) rounding drift (Excel half-up rounding).
    await textarea.fill(
        SAMPLE_HOURS.map((h) =>
            roundedEnergy(h.energyMwh ?? 0, 1, 2)
                .toFixed(2)
                .replace(".", ","),
        ).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "rounding_drift");
    await expect(verdict).toContainText("0,01 MWh");

    // Generic value mismatch exercising grouped TR/EN formats and dot-only diff row.
    await textarea.fill(
        SAMPLE_HOURS.map((h) => {
            if (h.hour === 7) return "1.234";
            if (h.hour === 8) return "2.846,00";
            if (h.hour === 9) return "4,512.00";
            if (h.hour === 10) return "6,100";
            return h.formattedTr;
        }).join("\n"),
    );
    await expect(verdict).toHaveAttribute("data-issue", "value_mismatch");

    // Ambiguous comma prompt + EN locale confirmation (1,234 treated as 1234 thousands).
    await textarea.fill(
        SAMPLE_HOURS.map((h) => {
            if (h.energyMwh === 0) return "0";
            if (h.energyMwh! < 1) return h.formattedTr.replace(",", ".");
            return h.formattedTr;
        }).join("\n"),
    );
    await expect(page.getByTestId("locale-confirmation")).toBeVisible();
    await page
        .getByRole("button", {
            name: "İngilizce Excel (nokta = ondalık, virgül = binlik)",
        })
        .click();
    await expect(verdict).toHaveAttribute("data-issue", "scaling_1000x");

    // Header row + underlying decimal mismatch (25 lines).
    await textarea.fill(`Tahmin (MWh)\n${QUICK_TEST_CASES.decimalSwap}`);
    await expect(verdict).toHaveAttribute("data-status", "mismatch");
    await expect(verdict).toContainText("Başlık satırı");

    // 14 sunlit rows from Excel and 15 rows (header + 14 sunlit rows).
    const sunlitText = SAMPLE_HOURS.filter((h) => h.sunlit)
        .map((h) => h.formattedTr)
        .join("\n");
    await textarea.fill(sunlitText);
    await expect(verdict).toHaveAttribute("data-issue", "row_count");
    await expect(verdict).toContainText("06:00–19:00");

    await textarea.fill(`Tahmin (MWh)\n${sunlitText}`);
    await expect(verdict).toHaveAttribute("data-issue", "row_count");
    await expect(verdict).toContainText("15 satır yapıştırıldı");

    // Extra rows (26 lines) and non-numeric TSV.
    await textarea.fill([...lines, "0,000", "0,000"].join("\n"));
    await expect(verdict).toHaveAttribute("data-issue", "row_count");
    await expect(verdict).toContainText("2 fazla satır");

    await textarea.fill("Saat\tBirim");
    await expect(verdict).toHaveAttribute("data-issue", "row_count");
});

test.describe("mobile 390x844 ergonomics and reduced-motion", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("has zero overflow, 48px targets, working paste-back, reduced-motion safety and zero axe issues", async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto(forecastFilePath);
        await expect(
            page.getByRole("button", { name: "24 saati kopyala" }),
        ).toBeEnabled();

        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);

        const mobileLayout = await inspectLayoutPolish(page);
        expect(mobileLayout.tableFitsWrap).toBe(true);
        expect(mobileLayout.captionFitsWrap).toBe(true);
        expect(mobileLayout.cardCount).toBe(3);
        for (const style of mobileLayout.cardStyles) {
            expect(style.cardLine).toBe("none");
            expect(style.descLine).toBe("none");
            expect(style.strongLine).toBe("underline");
        }
        expect(mobileLayout.orphanArrows).toEqual([]);
        expect(mobileLayout.middotAttachedToDate).toBe(true);
        expect(mobileLayout.captionMiddotsAttached).toBe(true);

        // Every stage button and action link meets >= 48x48 touch target dimensions,
        // decorative sparkline column is hidden at <= 480px, and buttons align cleanly.
        const mobileMetrics = await page.evaluate(() => {
            const stage = document.querySelector("#tahmin-dosyasi-testi")!;
            const controls = [
                ...stage.querySelectorAll<HTMLElement>("button, a"),
            ];
            const minWidth = Math.min(
                ...controls.map((el) => el.getBoundingClientRect().width),
            );
            const minHeight = Math.min(
                ...controls.map((el) => el.getBoundingClientRect().height),
            );

            const table = document.querySelector<HTMLTableElement>(
                '[data-testid="sample-forecast-table"]',
            )!;
            const barHeaderDisplay = getComputedStyle(
                table.querySelector("thead th:nth-child(3)")!,
            ).display;

            // Action row controls stack full-width flush with their container.
            const firstAction = stage.querySelector("button")!;
            const actionRow = firstAction.parentElement!;
            const actionRowRect = actionRow.getBoundingClientRect();
            const actionRects = [
                ...actionRow.querySelectorAll<HTMLElement>("button, a"),
            ].map((el) => el.getBoundingClientRect());
            const actionsAlignedFullWidth = actionRects.every(
                (r) =>
                    Math.abs(r.left - actionRowRect.left) <= 1 &&
                    Math.abs(r.right - actionRowRect.right) <= 1,
            );

            // Preset buttons form a clean 2-column grid with the odd 5th pill spanning full width.
            const presetGroup = stage.querySelector<HTMLElement>(
                '[role="group"][aria-label="Hazır test örnekleri"]',
            )!;
            const presetRect = presetGroup.getBoundingClientRect();
            const presetButtons = [
                ...presetGroup.querySelectorAll<HTMLButtonElement>("button"),
            ].map((b) => b.getBoundingClientRect());
            const presetsBalanced =
                presetButtons.length === 5 &&
                Math.abs(presetButtons[0]!.left - presetRect.left) <= 1 &&
                Math.abs(presetButtons[1]!.right - presetRect.right) <= 1 &&
                Math.abs(presetButtons[0]!.top - presetButtons[1]!.top) <= 1 &&
                Math.abs(presetButtons[2]!.left - presetRect.left) <= 1 &&
                Math.abs(presetButtons[3]!.right - presetRect.right) <= 1 &&
                Math.abs(presetButtons[2]!.top - presetButtons[3]!.top) <= 1 &&
                Math.abs(presetButtons[4]!.left - presetRect.left) <= 1 &&
                Math.abs(presetButtons[4]!.right - presetRect.right) <= 1;

            return {
                minWidth,
                minHeight,
                barHeaderDisplay,
                actionsAlignedFullWidth,
                presetsBalanced,
            };
        });
        expect(mobileMetrics.minWidth).toBeGreaterThanOrEqual(48);
        expect(mobileMetrics.minHeight).toBeGreaterThanOrEqual(48);
        expect(mobileMetrics.barHeaderDisplay).toBe("none");
        expect(mobileMetrics.actionsAlignedFullWidth).toBe(true);
        expect(mobileMetrics.presetsBalanced).toBe(true);

        // Large text scale (32px root font size at 390px) still reflows without horizontal overflow.
        const largeTextOverflow = await page.evaluate(() => {
            const prev = document.documentElement.style.fontSize;
            document.documentElement.style.fontSize = "32px";
            const overflow =
                document.documentElement.scrollWidth > window.innerWidth;
            document.documentElement.style.fontSize = prev;
            return overflow;
        });
        expect(largeTextOverflow).toBe(false);

        await page.getByRole("button", { name: "Ondalık hatası" }).click();
        const verdict = page.getByRole("status", {
            name: "Yapıştırma doğrulama sonucu",
        });
        await expect(verdict).toHaveAttribute(
            "data-issue",
            "decimal_separator",
        );

        // Diff table fits inside its wrapper on mobile, keeps short numbers like 5.729 intact on one line,
        // and 6-button preset grid stays balanced.
        const afterPasteMobile = await page.evaluate(() => {
            const diffWrap = document.querySelector<HTMLElement>(
                '[data-testid="paste-diff-table"]',
            )!;
            const diffTable = diffWrap.querySelector("table")!;
            const pastedCell = diffTable.querySelector(
                "tbody td:nth-child(3)",
            )!;
            const pastedRange = document.createRange();
            pastedRange.selectNodeContents(pastedCell);
            const pastedRects = [...pastedRange.getClientRects()];
            const pastedSingleLine =
                pastedRects.length > 0 &&
                pastedRects.every(
                    (r) => Math.abs(r.top - pastedRects[0]!.top) <= 2,
                );
            const presetGroup = document.querySelector<HTMLElement>(
                '[role="group"][aria-label="Hazır test örnekleri"]',
            )!;
            const presetRect = presetGroup.getBoundingClientRect();
            const btns = [
                ...presetGroup.querySelectorAll<HTMLButtonElement>("button"),
            ].map((b) => b.getBoundingClientRect());
            return {
                diffFitsWrap: diffTable.scrollWidth <= diffWrap.clientWidth + 1,
                pastedSingleLine,
                sixPresetsBalanced:
                    btns.length === 6 &&
                    Math.abs(btns[4]!.left - presetRect.left) <= 1 &&
                    Math.abs(btns[5]!.right - presetRect.right) <= 1 &&
                    Math.abs(btns[4]!.top - btns[5]!.top) <= 1 &&
                    Math.min(...btns.map((b) => b.height)) >= 48,
            };
        });
        expect(afterPasteMobile.diffFitsWrap).toBe(true);
        expect(afterPasteMobile.pastedSingleLine).toBe(true);
        expect(afterPasteMobile.sixPresetsBalanced).toBe(true);

        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
});
