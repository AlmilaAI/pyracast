import { expect, test, type Page } from "./support/test";
import { mockApi, region } from "./support/workspace";

async function openForecast(page: Page, width: number) {
    await page.setViewportSize({ width, height: 900 });
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                plant_id: 21,
                date: "2026-11-11",
                timezone: region.timezone,
                source_kind: "forecast",
                freshness: "fresh",
                collected_at: "2026-11-11T05:00:00Z",
                result: {
                    complete: true,
                    coverage_fraction: 1,
                    intervals: [
                        {
                            start: "2026-11-11T07:00:00Z",
                            end: "2026-11-11T08:00:00Z",
                            mean_power_mw: 0.5,
                            energy_mwh: 0.5,
                        },
                    ],
                },
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    return page.locator("details.interval-details");
}

test("wide content supports keyboard scrolling and adapts to viewport width", async ({
    page,
}) => {
    const details = await openForecast(page, 390);
    const summary = details.locator("summary");
    const scroll = details.locator(".table-scroll");
    await scroll.locator("table").evaluate((table) => {
        table.style.minWidth = "700px";
    });
    await expect(scroll).toHaveAttribute("role", "region");
    await expect(scroll).toHaveAccessibleName("Hourly values");
    await expect(scroll).toHaveAttribute("tabindex", "0");
    await summary.focus();
    await page.keyboard.press("Tab");
    await expect(scroll).toBeFocused();
    await page.keyboard.press("ArrowRight");
    await expect
        .poll(() => scroll.evaluate((element) => element.scrollLeft))
        .toBeGreaterThan(0);

    await page.setViewportSize({ width: 1440, height: 900 });
    await expect(scroll).not.toHaveAttribute("tabindex");
    await expect(scroll).not.toHaveAttribute("role");
    await expect(scroll).not.toHaveAttribute("aria-label");
    await expect(details.getByRole("table")).toHaveAccessibleName(
        "Hourly values",
    );

    await page.setViewportSize({ width: 390, height: 900 });
    await expect(scroll).toHaveAttribute("tabindex", "0");
    await expect(scroll).toHaveAccessibleName("Hourly values");
});

test("scroll regions follow table content width and closed details reopening", async ({
    page,
}) => {
    const details = await openForecast(page, 1440);
    const summary = details.locator("summary");
    const scroll = details.locator(".table-scroll");
    await expect(scroll).toBeVisible();
    await expect(scroll).not.toHaveAttribute("tabindex");
    const width = await scroll.evaluate((element) => element.clientWidth);
    await scroll.locator("table").evaluate((table, minimumWidth) => {
        table.style.minWidth = `${minimumWidth}px`;
    }, width + 200);
    await expect(scroll).toHaveAttribute("tabindex", "0");
    await expect(scroll).toHaveAccessibleName("Hourly values");
    expect(await scroll.evaluate((element) => element.clientWidth)).toBe(width);

    await summary.click();
    await expect(scroll).toBeHidden();
    await expect(
        page.getByRole("region", { name: "Hourly values" }),
    ).toHaveCount(0);
    await summary.click();
    await expect(scroll).toHaveAttribute("tabindex", "0");
    await expect(scroll).toHaveAccessibleName("Hourly values");
    await scroll.locator("table").evaluate((table) => {
        table.style.removeProperty("min-width");
    });
    await expect(scroll).not.toHaveAttribute("tabindex");
    await expect(scroll).not.toHaveAttribute("role");
    await expect(scroll).not.toHaveAttribute("aria-label");
});

test("a fitting hourly table is never announced as a scroll region, not even on its first frame", async ({
    page,
}) => {
    await page.addInitScript(() => {
        const seen = new Set<string>();
        new MutationObserver(() => {
            for (const wrapper of document.querySelectorAll(
                "details.interval-details > .table-scroll",
            ))
                seen.add(wrapper.getAttribute("role") ?? "none");
            document.documentElement.dataset.scrollRoles = [...seen].join();
        }).observe(document, {
            subtree: true,
            childList: true,
            attributes: true,
            attributeFilter: ["role"],
        });
    });
    const details = await openForecast(page, 390);
    const scroll = details.locator(".table-scroll");
    await expect(scroll).toBeVisible();
    expect(
        await scroll.evaluate(
            (element) => element.scrollWidth <= element.clientWidth,
        ),
    ).toBe(true);
    await expect(page.locator("html")).toHaveAttribute(
        "data-scroll-roles",
        "none",
    );
});

test("simplified forecast intervals fit mobile without an extra scroll tab stop", async ({
    page,
}) => {
    const details = await openForecast(page, 390);
    const summary = details.locator("summary");
    const scroll = details.locator(".table-scroll");
    await expect(details.getByRole("columnheader")).toHaveText([
        "Time",
        "Forecast (MWh)",
    ]);
    expect(
        await scroll.evaluate(
            (element) => element.scrollWidth <= element.clientWidth,
        ),
    ).toBe(true);
    await expect(scroll).not.toHaveAttribute("tabindex");
    await expect(scroll).not.toHaveAttribute("role");
    await expect(scroll).not.toHaveAttribute("aria-label");
    await summary.focus();
    await page.keyboard.press("Tab");
    await expect(scroll).not.toBeFocused();
});
