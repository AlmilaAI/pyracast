import type { Page } from "@playwright/test";
import {
    comparisonHour,
    hourlyComparison,
    mockPublishedForecast,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { answer } from "./support/workspace";

const TODAY = "2026-11-12";

/** Every read of a forecast day and of its comparison, in the order the page sends them. */
async function openDay(
    page: Page,
    date: string,
    {
        failing,
        held = new Map(),
    }: { failing?: string; held?: Map<string, Promise<void>> } = {},
) {
    await page.clock.install({ time: new Date(`${TODAY}T12:00:00Z`) });
    await mockPublishedForecast(page, "tr");
    const reads: string[] = [];
    let running = 0;
    let most = 0;
    const respond = async (read: string, json: () => unknown) => {
        reads.push(read);
        most = Math.max(most, ++running);
        await new Promise((resolve) => setTimeout(resolve, 20));
        await held.get(read);
        running--;
        return read === failing
            ? { status: 503, json: { code: "unavailable", message: "Busy" } }
            : { json: json() };
    };
    await page.route("**/plants/21/forecast/?**", async (route) => {
        const day = new URL(route.request().url()).searchParams.get("date")!;
        await route.fulfill(
            await respond(`forecast ${day}`, () => ({
                ...publishedForecast(60),
                date: day,
            })),
        );
    });
    await page.route("**/plants/21/performance/**", async (route) => {
        const day = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const base = hourlyComparison();
        const hours = [
            comparisonHour(day, 9, 5, Number(day.slice(-2))),
            comparisonHour(day, 10, 6, 1),
        ];
        await route.fulfill(
            await respond(`performance ${day}`, () =>
                answer("PerformanceOutput", {
                    ...base,
                    start_date: day,
                    end_date: day,
                    days: [{ ...base.days.at(-1)!, date: day, hours }],
                }),
            ),
        );
    });
    await page.goto(`${plantPath}/forecast/?date=${date}`);
    return {
        reads,
        held,
        startAgain: () => {
            reads.length = 0;
            most = 0;
        },
        most: () => most,
    };
}

const total = (page: Page) => page.locator(".day-total");

test("the days beside a past day are read one request at a time and open without waiting", async ({
    page,
}) => {
    const seen = await openDay(page, "2026-11-08");
    await expect(total(page)).toContainText("9,000");
    const own = ["forecast 2026-11-08", "performance 2026-11-08"];
    await expect
        .poll(() => seen.reads.slice(2))
        .toEqual([
            "forecast 2026-11-07",
            "performance 2026-11-07",
            "forecast 2026-11-09",
            "performance 2026-11-09",
        ]);
    expect(seen.reads.slice(0, 2).sort()).toEqual(own);

    expect(seen.most()).toBe(2);

    await page.clock.fastForward(10_000);
    const { promise: until, resolve: release } = Promise.withResolvers<void>();
    const opened = ["forecast 2026-11-07", "performance 2026-11-07"];
    for (const read of opened) seen.held.set(read, until);
    seen.startAgain();
    await page.getByRole("button", { name: "Önceki gün" }).click();
    // Shown at once, and read again behind it before any other day.
    await expect(total(page)).toContainText("8,000");
    await page.waitForTimeout(1_000);
    expect(seen.reads.toSorted()).toEqual(opened);
    release();
    // The day just left is still held; only the new neighbour is read.
    await expect
        .poll(() => seen.reads.slice(2))
        .toEqual(["forecast 2026-11-06", "performance 2026-11-06"]);
});

test("a poll of yesterday does not read the days beside it again", async ({
    page,
}) => {
    const seen = await openDay(page, "2026-11-11");
    await expect.poll(() => seen.reads).toHaveLength(5);
    seen.startAgain();
    // Longer than an answer that no screen shows is held.
    await page.clock.fastForward(901_000);
    await expect
        .poll(() => new Set(seen.reads))
        .toEqual(new Set(["forecast 2026-11-11", "performance 2026-11-11"]));
    await page.waitForTimeout(1_000);
    expect(seen.reads).not.toContain("forecast 2026-11-10");
});

test("beside yesterday today's forecast is read without a comparison", async ({
    page,
}) => {
    const seen = await openDay(page, "2026-11-11");
    await expect(total(page)).toContainText("12,000");
    await expect
        .poll(() => seen.reads.slice(2))
        .toEqual([
            "forecast 2026-11-10",
            "performance 2026-11-10",
            `forecast ${TODAY}`,
        ]);
});

test("a read ahead that fails ends the others and leaves the day as it is", async ({
    page,
}) => {
    const seen = await openDay(page, "2026-11-08", {
        failing: "forecast 2026-11-07",
    });
    await expect.poll(() => seen.reads).toHaveLength(3);
    // Longer than the pause before the first read ahead.
    await page.waitForTimeout(1_000);
    expect(seen.reads.at(-1)).toBe("forecast 2026-11-07");
    await expect(total(page)).toContainText("9,000");
    await expect(page.getByText("Busy")).toHaveCount(0);
});

test("the first day has only a next one, and leaving ends what was still to be read", async ({
    page,
}) => {
    const { promise: until, resolve: release } = Promise.withResolvers<void>();
    const read = "forecast 2025-11-12";
    const seen = await openDay(page, "2025-11-11", {
        held: new Map([[read, until]]),
    });
    await expect.poll(() => seen.reads.slice(2)).toEqual([read]);
    await page.getByRole("button", { name: "Yarın", exact: true }).click();
    await expect(page).toHaveURL(/date=2026-11-13/);
    release();
    await expect.poll(() => seen.reads.at(-1)).toBe("forecast 2026-11-13");
    await page.waitForTimeout(300);
    expect(seen.reads).not.toContain("performance 2025-11-12");
});

for (const [name, date] of [
    ["today", TODAY],
    ["tomorrow", "2026-11-13"],
] as const)
    test(`${name} reads no other day`, async ({ page }) => {
        const seen = await openDay(page, date);
        await expect(total(page)).toContainText("12,000");
        await page.waitForTimeout(1_000);
        expect(new Set(seen.reads)).toEqual(new Set([`forecast ${date}`]));
    });
