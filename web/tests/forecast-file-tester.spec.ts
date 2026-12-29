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

    // Exact 24/24 round-trip match.
    const exact = validatePastedColumn(`${SAMPLE_PLAN_COLUMN}\r\n`);
    expect(exact.status).toBe("exact");
    expect(exact.primaryIssue).toBe("exact");
    expect(exact.matchedCount).toBe(24);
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

    // Multi-column TSV paste extracts the MWh column cleanly.
    const tsv = SAMPLE_HOURS.map((h) => `${h.clock}\t${h.formattedTr}`).join(
        "\n",
    );
    const tsvResult = validatePastedColumn(tsv);
    expect(tsvResult.status).toBe("exact");
    expect(tsvResult.multiColumnExtracted).toBe(true);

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
            page.getByRole("link", {
                name: "Kendi santralimin tahminini dene",
            }),
        ).toHaveAttribute("href", signUpPath("tr"));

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
        name: "Excel'den kopyaladığınız 24 saatlik sütunu yapıştırın",
    });
    const verdict = page.getByRole("status", {
        name: "Yapıştırma doğrulama sonucu",
    });

    // 2. Exact round-trip match.
    await textarea.fill(SAMPLE_PLAN_COLUMN);
    await expect(verdict).toHaveAttribute("data-status", "exact");
    await expect(verdict).toContainText("24 saatin 24'ü bire bir eşleşti");

    // 3. Single-row comma/dot swap via quick-case button + explicit locale confirmation.
    await page.getByRole("button", { name: "Ondalık hatasını dene" }).click();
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
    await page.getByRole("button", { name: "1 satır kaymayı dene" }).click();
    await expect(verdict).toHaveAttribute("data-issue", "row_shift");
    await expect(verdict).toContainText("08:00");
    await expect(verdict).toContainText("09:00");

    // 6. 1,000x scaling.
    await page
        .getByRole("button", { name: "1.000× birim hatasını dene" })
        .click();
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
    await page
        .getByRole("button", { name: "Paylaşım bağlantısını kopyala" })
        .click();
    const shareStatus = page.getByRole("status", {
        name: "Bağlantı paylaşım durumu",
    });
    await expect(shareStatus).toContainText("Sayfa bağlantısı kopyalandı");
    await page
        .getByRole("button", { name: "Paylaşım bağlantısını kopyala" })
        .click();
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

    await page
        .getByRole("button", { name: "Paylaşım bağlantısını kopyala" })
        .click();
    await expect(shareStatus).toContainText("Bağlantı kopyalanamadı.");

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
        page.getByRole("button", { name: "Doğru örneği dene" }),
    ).toBeEnabled();

    const textarea = page.getByRole("textbox", {
        name: "Excel'den kopyaladığınız 24 saatlik sütunu yapıştırın",
    });
    const verdict = page.getByRole("status", {
        name: "Yapıştırma doğrulama sonucu",
    });
    const lines = SAMPLE_PLAN_COLUMN.split("\n");

    // Quick-case exact button and clear button.
    await page.getByRole("button", { name: "Doğru örneği dene" }).click();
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

        // Every stage button meets >= 48px touch target height.
        const minButtonHeight = await page.evaluate(() => {
            const stage = document.querySelector("#tahmin-dosyasi-testi");
            if (!stage) return 0;
            const buttons = [...stage.querySelectorAll("button")];
            return Math.min(
                ...buttons.map((b) => b.getBoundingClientRect().height),
            );
        });
        expect(minButtonHeight).toBeGreaterThanOrEqual(48);

        await page
            .getByRole("button", { name: "Ondalık hatasını dene" })
            .click();
        const verdict = page.getByRole("status", {
            name: "Yapıştırma doğrulama sonucu",
        });
        await expect(verdict).toHaveAttribute(
            "data-issue",
            "decimal_separator",
        );

        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
});
