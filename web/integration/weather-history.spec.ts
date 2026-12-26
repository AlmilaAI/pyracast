import { expect, test, type Locator, type Page } from "@playwright/test";
import { signInToConsole } from "./support/console";

async function visibleBox(locator: Locator) {
    await expect(locator).toBeVisible();
    const box = await locator.boundingBox();
    if (!box) throw new Error("Visible control has no bounding box");
    return box;
}

async function expectPageFits(page: Page, width: number) {
    const layout = await page.evaluate(() => ({
        width: document.documentElement.scrollWidth,
        outside: Array.from(document.querySelectorAll("main *"))
            .filter(
                (element) =>
                    element.getBoundingClientRect().right > window.innerWidth,
            )
            .map((element) =>
                [element.tagName, element.id, element.className].join(" "),
            )
            .slice(0, 15),
    }));
    expect(layout.width, layout.outside.join(", ")).toBeLessThanOrEqual(width);
}

test("weather history controls fit both languages and show mobile action results", async ({
    page,
}) => {
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        process.env.BROWSER_CONSOLE_RECOVERY_CODES!,
    );
    const plant = `/admin/plants/${process.env.BROWSER_WEATHER_REGION!}/#weather-history`;
    for (const labels of [
        {
            preparation: "Preparation",
            history: "Weather history",
            paidService: "Paid weather service",
            usage: "Usage details",
            terms: "Update verified provider terms",
            opening: "Record opening balance statement",
            stopped: "Stopped: The weather service is not responding",
            retry: "Retry point",
            manage: "Manage in settings",
            repair: "Monthly repair call limit per point",
            detail: /records ready$/,
            load: "Initial call limit per point",
            month: "Monthly call limit",
            rechecks: [
                "2 records awaiting recheck",
                "20 records awaiting recheck",
            ],
            lastCalls: [
                "Calls in previous load: 2",
                "Calls in previous load: 20",
            ],
            next: /^Next attempt: .*13:00$/,
            alarm: "Weather collection requests returned no data",
            help: "At least 20 requests yielded no weather data. Check the point in Settings.",
        },
        {
            preparation: "Hazırlık",
            history: "Hava geçmişi",
            paidService: "Ücretli hava servisi",
            usage: "Kullanım ayrıntıları",
            terms: "Doğrulanmış sağlayıcı koşullarını güncelle",
            opening: "Açılış bakiyesi beyanını kaydet",
            stopped: "Durdu: Hava servisi yanıt vermiyor",
            retry: "Noktayı yeniden dene",
            manage: "Ayarlarda yönet",
            repair: "Nokta başına aylık onarım istek sınırı",
            detail: /tanesi hazır$/,
            load: "Nokta başına başlangıç istek sınırı",
            month: "Aylık istek sınırı",
            rechecks: [
                "2 kayıt yeniden kontrol edilmeyi bekliyor",
                "20 kayıt yeniden kontrol edilmeyi bekliyor",
            ],
            lastCalls: [
                "Önceki yüklemedeki çağrı sayısı: 2",
                "Önceki yüklemedeki çağrı sayısı: 20",
            ],
            next: /^Sonraki deneme: .*13:00$/,
            alarm: "Hava verisi toplama isteklerinden veri alınamadı",
            help: "En az 20 istekte hava verisi alınamadı. Ayarlar'dan noktayı kontrol edin.",
        },
    ] as const) {
        if (labels.history === "Hava geçmişi") {
            await page.getByRole("button", { name: "Türkçe" }).click();
            await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        }
        for (const width of [390, 1280, 1440]) {
            await page.setViewportSize({ width, height: 900 });
            await page.goto(plant);
            const panel = page.getByRole("region", {
                name: labels.preparation,
            });
            await expect(panel).toHaveCount(1);
            const title = await visibleBox(
                panel.getByText(labels.history, { exact: true }),
            );
            const state = await visibleBox(
                panel.getByText(labels.stopped, { exact: true }),
            );
            const detail = await visibleBox(panel.getByText(labels.detail));
            const retry = panel.getByRole("link", {
                name: labels.manage,
                exact: true,
            });
            const action = await visibleBox(retry);
            if (width === 390) {
                const rail = await visibleBox(page.locator(".rail"));
                expect(title.y).toBeGreaterThanOrEqual(rail.y + rail.height);
            }
            await retry.focus();
            await expect(retry).toBeFocused();
            if (width === 390) {
                expect(state.y).toBeGreaterThanOrEqual(title.y + title.height);
                expect(detail.y).toBeGreaterThanOrEqual(state.y + state.height);
                expect(action.y).toBeGreaterThanOrEqual(
                    detail.y + detail.height,
                );
            } else {
                expect(state.x).toBeGreaterThan(title.x);
                expect(action.x).toBeGreaterThan(title.x);
                expect(Math.abs(state.y - title.y)).toBeLessThan(action.height);
                expect(Math.abs(action.y - title.y)).toBeLessThan(
                    action.height,
                );
            }
            await expectPageFits(page, width);

            await page.goto("/admin/settings/#weather-history");
            await visibleBox(
                page.getByRole("button", { name: labels.retry, exact: true }),
            );
            await expect(
                page.getByRole("heading", {
                    name: labels.paidService,
                    exact: true,
                }),
            ).toBeVisible();
            await expectPageFits(page, width);
            const usageToggle = page.getByText(labels.usage, { exact: true });
            await usageToggle.click();
            for (const title of [labels.terms, labels.opening]) {
                const toggle = page.getByText(title, { exact: true });
                await toggle.click();
                await expect(
                    toggle.locator("..").getByRole("textbox").first(),
                ).toBeVisible();
                await expectPageFits(page, width);
                await toggle.click();
            }
            for (const field of [labels.load, labels.repair, labels.month]) {
                const accessibleName = new RegExp(`^${field}:?$`);
                const input = await visibleBox(page.getByLabel(accessibleName));
                const label = await visibleBox(
                    page.locator("label").filter({ hasText: accessibleName }),
                );
                expect(input.y).toBeGreaterThanOrEqual(label.y + label.height);
            }
            await expectPageFits(page, width);
            await usageToggle.click();
        }

        await page.setViewportSize({ width: 390, height: 900 });
        const quiet = process.env.BROWSER_WEATHER_RECHECK_REGION!;
        const tripped = process.env.BROWSER_WEATHER_TRIAL_REGION!;
        for (const [index, region] of [
            [0, quiet],
            [1, tripped],
        ] as const) {
            await page.goto(`/admin/plants/${region}/#weather-history`);
            const panel = page.getByRole("region", {
                name: labels.preparation,
            });
            await expect(panel.getByText(labels.lastCalls[index])).toHaveCount(
                0,
            );
            await expect(
                panel.getByText(labels.rechecks[index], { exact: true }),
            ).toBeVisible();
            await expect(panel.getByText(labels.next)).toBeVisible();
            await expect(
                panel.getByText(labels.help, { exact: true }),
            ).toHaveCount(Number(region === tripped));
            await expect(
                panel.getByRole("button", { name: labels.retry, exact: true }),
            ).toHaveCount(0);
            await expectPageFits(page, 390);
        }

        await page.goto("/admin/settings/?issue=weather_history_no_data");
        await expect(
            page.getByText(labels.alarm, { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText(labels.help, { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText("39.00, 35.20", { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText("Weather history without data", { exact: true }),
        ).toHaveCount(0);
        await expectPageFits(page, 390);
    }

    await page.setViewportSize({ width: 390, height: 900 });
    await page.getByRole("button", { name: "English" }).click();
    await page.goto(plant);
    await page.getByRole("link", { name: "Manage in settings" }).click();
    await page
        .getByRole("button", { name: "Retry point", exact: true })
        .click();
    const retryNotice = page.getByRole("status").filter({
        hasText: "Weather collection for this point will try again.",
    });
    await expect(retryNotice).toBeInViewport();
    const rail = await visibleBox(page.locator(".rail"));
    expect((await visibleBox(retryNotice)).y).toBeGreaterThanOrEqual(
        rail.y + rail.height,
    );

    await page.goto("/admin/settings/#weather-history");
    await page.getByText("Usage details", { exact: true }).click();
    await page
        .getByRole("spinbutton", { name: /^Initial call limit per point:?$/ })
        .fill("1");
    await page.getByRole("button", { name: "Save call limits" }).click();
    const saveNotice = page.getByRole("status").filter({
        hasText: "Weather collection call limits saved.",
    });
    await expect(page).toHaveURL(/\/admin\/settings\/#weather-history$/);
    await expect(saveNotice).toBeInViewport();
    expect((await visibleBox(saveNotice)).y).toBeGreaterThanOrEqual(
        rail.y + rail.height,
    );
});
