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
            stopped: "Stopped: The weather service is not responding",
            retry: "Retry",
            detail: /calls in this load$/,
            load: "Call limit per load",
            month: "Monthly call limit",
            rechecks: [
                "2 records awaiting recheck",
                "20 records awaiting recheck",
            ],
            lastCalls: [
                "Calls in previous load: 2",
                "Calls in previous load: 20",
            ],
            next: /^Next attempt: .*08:00 UTC$/,
            alarm: "Weather history requests returned no data",
            help: "At least 20 requests yielded no weather history. Check the archive requests.",
        },
        {
            preparation: "Hazırlık",
            history: "Hava geçmişi",
            stopped: "Durdu: Hava servisi yanıt vermiyor",
            retry: "Yeniden dene",
            detail: /Bu yüklemede .* çağrı$/,
            load: "Yükleme başına çağrı sınırı",
            month: "Aylık çağrı sınırı",
            rechecks: [
                "2 kayıt yeniden kontrol edilmeyi bekliyor",
                "20 kayıt yeniden kontrol edilmeyi bekliyor",
            ],
            lastCalls: [
                "Önceki yüklemedeki çağrı sayısı: 2",
                "Önceki yüklemedeki çağrı sayısı: 20",
            ],
            next: /^Sonraki deneme: .*08:00 UTC$/,
            alarm: "Hava geçmişi isteklerinden veri alınamadı",
            help: "En az 20 istekte hava geçmişi alınamadı. Arşiv isteklerini kontrol edin.",
        },
    ] as const) {
        if (labels.history === "Hava geçmişi") {
            await page.getByRole("button", { name: "Türkçe" }).click();
            await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        }
        for (const width of [390, 1440]) {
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
            const retry = panel.getByRole("button", {
                name: labels.retry,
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
            for (const field of [labels.load, labels.month]) {
                const accessibleName = new RegExp(`^${field}:?$`);
                const input = await visibleBox(page.getByLabel(accessibleName));
                const label = await visibleBox(
                    page.locator("label").filter({ hasText: accessibleName }),
                );
                expect(input.y).toBeGreaterThanOrEqual(label.y + label.height);
            }
            await expectPageFits(page, width);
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
            await expect(
                panel.getByText(labels.lastCalls[index]),
            ).toBeVisible();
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

        await page.goto("/admin/plants/?issue=weather_history_no_data");
        await expect(
            page.getByText(labels.alarm, { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText(labels.help, { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("link", {
                name: "Weather history without data",
                exact: true,
            }),
        ).toHaveAttribute("href", `/admin/plants/${tripped}/#weather-history`);
        await expectPageFits(page, 390);
    }

    await page.setViewportSize({ width: 390, height: 900 });
    await page.getByRole("button", { name: "English" }).click();
    await page.goto(plant);
    await page.getByRole("button", { name: "Retry", exact: true }).click();
    const retryNotice = page.getByRole("status").filter({
        hasText: "Weather history will try again.",
    });
    await expect(retryNotice).toBeInViewport();
    const rail = await visibleBox(page.locator(".rail"));
    expect((await visibleBox(retryNotice)).y).toBeGreaterThanOrEqual(
        rail.y + rail.height,
    );

    await page.goto("/admin/settings/#weather-history");
    await page
        .getByRole("spinbutton", { name: /^Call limit per load:?$/ })
        .fill("1");
    await page.getByRole("button", { name: "Save call limits" }).click();
    const saveNotice = page.getByRole("status").filter({
        hasText: "Weather history call limits saved.",
    });
    await expect(page).toHaveURL(/\/admin\/settings\/#weather-history$/);
    await expect(saveNotice).toBeInViewport();
    expect((await visibleBox(saveNotice)).y).toBeGreaterThanOrEqual(
        rail.y + rail.height,
    );
});
