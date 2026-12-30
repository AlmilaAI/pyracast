import { expect, test, type Download, type Locator } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { accessibilityViolations } from "../tests/support/accessibility";
import { downloadedRows } from "../tests/support/workbook";

const WEEKDAYS =
    "Sunday Monday Tuesday Wednesday Thursday Friday Saturday".split(" ");
const MONTHS =
    "January February March April May June July August September October November December".split(
        " ",
    );

function shownDay(isoDay: string, todayIso?: string): string {
    const [year = 0, month = 0, day = 0] = isoDay.split("-").map(Number);
    const utc = new Date(Date.UTC(year, month - 1, day));
    const base = `${WEEKDAYS[utc.getUTCDay()]} ${day} ${MONTHS[month - 1]}`;
    if (todayIso) {
        const diff = Math.round(
            (utc.getTime() - Date.parse(`${todayIso}T00:00:00Z`)) / 86_400_000,
        );
        if (diff === 1) return `Tomorrow, ${base}`;
        if (diff === 0) return `Today, ${base}`;
        if (diff === -1) return `Yesterday, ${base}`;
        if (isoDay.slice(0, 4) !== todayIso.slice(0, 4))
            return `${base} ${year}`;
    }
    return base;
}

// The seeded day is the run's tomorrow, so its daylight total changes with the season.
async function expectShownTotal(shown: Locator, energyMwh: number) {
    await expect(shown).toHaveText(/^\d{1,3}(?:,\d{3})*\.\d{2}\sMWh$/);
    const figure = Number((await shown.innerText()).replace(/[^\d.]/g, ""));
    expect(Math.abs(figure - energyMwh)).toBeLessThanOrEqual(0.005);
}

function plantClock(instant: string): string {
    return new Intl.DateTimeFormat("sv-SE", {
        timeZone: "Europe/Istanbul",
        dateStyle: "short",
        timeStyle: "short",
    }).format(new Date(instant));
}

async function forecastHourlyRecords(download: Download) {
    const rows = await downloadedRows(download);
    const section = rows.findIndex((row) => row[0] === "Hourly values");
    expect(section).toBeGreaterThan(-1);
    const headerIndex = rows.findIndex(
        (row, index) => index > section && row[0] === "From" && row[1] === "To",
    );
    expect(headerIndex).toBeGreaterThan(section);
    const header = rows[headerIndex]!;
    const records: Record<string, string | number | null>[] = [];
    for (const row of rows.slice(headerIndex + 1)) {
        if (row[0] === null || row[1] === null) break;
        const entry: Record<string, string | number | null> = {};
        for (const [col, title] of header.entries()) {
            if (typeof title === "string") entry[title] = row[col] ?? null;
        }
        records.push(entry);
    }
    return records;
}

test("a customer manages one plant site through the real API", async ({
    page,
}, testInfo) => {
    test.setTimeout(60_000);
    await page.clock.setFixedTime(new Date(process.env.BROWSER_NOW!));
    await page.goto("/app/");
    await expect(page.getByLabel("Email", { exact: true })).toBeVisible();
    await page.screenshot({
        path: testInfo.outputPath("login-desktop.png"),
        fullPage: true,
    });
    await page
        .getByLabel("Email", { exact: true })
        .fill(process.env.BROWSER_EMAIL!);
    await page.getByLabel("Password").fill(process.env.BROWSER_PASSWORD!);
    await page
        .locator("form")
        .getByRole("button", { name: "Sign in", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();

    const forbidden = await page.evaluate(
        async ({ tenant, region }) => {
            const response = await fetch(
                `/api/tenants/${tenant}/regions/${region}/reminders/`,
                {
                    credentials: "same-origin",
                    cache: "no-store",
                },
            );
            return response.status;
        },
        {
            tenant: process.env.BROWSER_OTHER_TENANT,
            region: process.env.BROWSER_OTHER_REGION,
        },
    );
    expect(forbidden).toBe(403);

    await page.getByRole("link", { name: /Site/ }).click();
    await expect(
        page.getByRole("heading", { name: "Finish adding the plant" }),
    ).toBeVisible();
    await page.getByLabel("Plant name").fill("Browser plant");
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("radio", { name: /^Licensed/ }).check();
    await page
        .getByRole("radio", { name: "The plant's own company", exact: true })
        .check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel("Panel power (DC)").fill("130");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("100");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-01-01");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const created = page.waitForResponse(
        (response) =>
            response.request().method() === "POST" &&
            /\/plants\/$/.test(new URL(response.url()).pathname),
    );
    await page.getByRole("button", { name: "Save technical details" }).click();
    const createdPlant = (await (await created).json()) as {
        id: number;
        region_id: number;
        current_configuration: { id: number; revision: number };
    };
    expect(createdPlant.current_configuration.revision).toBe(1);
    const { id: tenantId } = await page.evaluate(async () => {
        const response = await fetch("/api/tenants/");
        const tenants = await response.json();
        return tenants.results[0] as { id: number };
    });
    const plantUrl = `/api/tenants/${tenantId}/regions/${createdPlant.region_id}/plants/${createdPlant.id}/`;
    await expect(
        page.getByRole("heading", { name: "Browser plant" }),
    ).toBeVisible();
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        process.env.BROWSER_DATE!,
    );
    await expect(
        page.getByRole("heading", { name: "Production forecast" }),
    ).toBeVisible();
    await expect(
        page.getByRole("img", { name: "Hourly production (MWh)" }),
    ).toBeVisible();
    await page.screenshot({
        path: testInfo.outputPath("generation-desktop.png"),
        fullPage: true,
    });
    const generationA11y = await accessibilityViolations(page);
    expect(
        generationA11y.filter(
            (item) => item.impact === "critical" || item.impact === "serious",
        ),
    ).toEqual([]);

    await expect(page.getByLabel("Interval", { exact: true })).toHaveCount(0);
    async function expectTableRows(date: string, name: string, rows: number) {
        const panel = page.locator("section.panel").filter({
            has: page.getByText(shownDay(date, process.env.BROWSER_TODAY), {
                exact: true,
            }),
        });
        await expect(panel.locator(".interval-section > h3")).toHaveText(name);
        await expect(
            panel.getByRole("table", { name }).getByRole("row"),
        ).toHaveCount(rows + 1);
    }
    const expectedDateRows = Number(process.env.BROWSER_DATE_ROWS);
    const expectedTodayRows = Number(process.env.BROWSER_TODAY_ROWS);
    expect(expectedDateRows).toBeGreaterThan(0);
    expect(expectedTodayRows).toBeGreaterThan(0);
    await expectTableRows(
        process.env.BROWSER_DATE!,
        "Hourly values",
        expectedDateRows,
    );
    await expect(
        page
            .getByRole("table", { name: "Hourly values" })
            .getByRole("columnheader"),
    ).toHaveText(["Time", "Forecast (MWh)"]);
    async function daylightForecast(resolution: 15 | 60) {
        const response = await page.request.get(`${plantUrl}forecast/`, {
            params: {
                date: process.env.BROWSER_DATE!,
                resolution_minutes: resolution,
            },
        });
        expect(response.status()).toBe(200);
        const forecast = (await response.json()) as {
            result: {
                resolution_minutes: number;
                daylight: {
                    complete: boolean;
                    coverage_fraction: number;
                    energy_mwh: number;
                    windows: { start: string; end: string }[];
                };
                intervals: {
                    start: string;
                    end: string;
                    energy_mwh: number;
                }[];
            };
        };
        expect(forecast.result.daylight.complete).toBe(true);
        expect(forecast.result.daylight.coverage_fraction).toBe(1);
        expect(forecast.result.daylight.energy_mwh).toBeGreaterThan(0);
        return forecast.result;
    }
    const hourlyForecast = await daylightForecast(60);
    expect(hourlyForecast.resolution_minutes).toBe(60);
    const hourlyDaylight = hourlyForecast.daylight;
    const dailyTotal = page
        .locator(".day-total")
        .filter({ hasText: /^Daily total/ })
        .locator("strong");
    await expectShownTotal(dailyTotal, hourlyDaylight.energy_mwh);
    await expect(page.locator(".day-total")).toHaveCount(1);
    async function expectDaylightForecastFile() {
        const download = page.waitForEvent("download");
        await page
            .getByRole("button", { name: "Download Excel", exact: true })
            .first()
            .click();
        const rows = await forecastHourlyRecords(await download);
        const daylightHours = hourlyForecast.intervals.filter((row) =>
            hourlyDaylight.windows.some(
                (window) =>
                    Date.parse(row.start) < Date.parse(window.end) &&
                    Date.parse(row.end) > Date.parse(window.start),
            ),
        );
        const firstNonZero = daylightHours.findIndex(
            (row) => Math.round(row.energy_mwh * 100) !== 0,
        );
        const lastNonZero = daylightHours.findLastIndex(
            (row) => Math.round(row.energy_mwh * 100) !== 0,
        );
        const listedHours =
            firstNonZero >= 0
                ? daylightHours.slice(firstNonZero, lastNonZero + 1)
                : daylightHours;
        expect(listedHours.length).toBeGreaterThan(0);
        expect(listedHours.length).toBeLessThan(
            hourlyForecast.intervals.length,
        );
        expect(
            rows.map((row) => [String(row.From), String(row.To).slice(-5)]),
        ).toEqual(
            listedHours.map((row) => [
                plantClock(row.start),
                plantClock(row.end).slice(-5),
            ]),
        );
        for (const [index, row] of listedHours.entries())
            expect(rows[index]?.["Forecast (MWh)"]).toBeCloseTo(
                row.energy_mwh,
                2,
            );
        return rows.length;
    }
    const fileHours = await expectDaylightForecastFile();
    const quarterFallback = await daylightForecast(15);
    expect(quarterFallback.resolution_minutes).toBe(60);
    expect(quarterFallback.daylight.energy_mwh).toBe(hourlyDaylight.energy_mwh);
    // Outage times are entered on the plant's wall clock, whatever zone the browser runs in.
    const outageTimes = await page.evaluate(() => {
        const plantInput = (minutesAgo: number) =>
            new Intl.DateTimeFormat("sv-SE", {
                timeZone: "Europe/Istanbul",
                year: "numeric",
                month: "2-digit",
                day: "2-digit",
                hour: "2-digit",
                minute: "2-digit",
                hourCycle: "h23",
            })
                .format(new Date(Date.now() - minutesAgo * 60_000))
                .replace(" ", "T");
        return {
            starts: plantInput(10),
            edited: plantInput(9),
            ends: plantInput(5),
        };
    });
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByRole("radio", { name: "The whole plant" }).check();
    await page.getByRole("radio", { name: "Not known yet" }).check();
    await page.getByLabel("Reason", { exact: true }).selectOption("inverter");
    await page.getByText("Add a title or notes", { exact: true }).click();
    await page
        .getByLabel("Title", { exact: true })
        .fill("Browser inverter outage");
    await page.getByLabel("Start", { exact: true }).fill(outageTimes.starts);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Browser inverter outage" }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect(
        page
            .locator(".day-total")
            .getByText("If the outage ends", { exact: true }),
    ).toBeVisible();
    await expect(
        page.locator(".day-total").getByText("Forecast", { exact: true }),
    ).toBeVisible();
    await expectShownTotal(
        page
            .locator(".day-total")
            .filter({ hasText: /^If the outage ends/ })
            .locator("strong"),
        hourlyDaylight.energy_mwh,
    );
    await expect(
        page
            .locator(".day-total")
            .filter({ hasText: /^Forecast/ })
            .locator("strong"),
    ).toHaveText("0.00 MWh");
    const outageDownload = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download Excel", exact: true })
        .first()
        .click();
    const outageRows = await forecastHourlyRecords(await outageDownload);
    expect(outageRows).toHaveLength(fileHours);
    expect(
        outageRows.some((row) => Number(row["If the outage ends (MWh)"]) > 0),
    ).toBe(true);
    expect(outageRows.every((row) => row["Forecast (MWh)"] === 0)).toBe(true);
    await page.screenshot({
        path: testInfo.outputPath("plant-outage-comparison-desktop.png"),
        fullPage: true,
    });
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Start", { exact: true }).fill(outageTimes.edited);
    const outageList = (await page.evaluate(async (url) => {
        const response = await fetch(`${url}outages/`);
        return response.json();
    }, plantUrl)) as {
        results: { id: number; revision: number; starts_at: string }[];
    };
    const reported = outageList.results[0]!;
    const changedMeanwhile = await page.evaluate(
        async ({ url, outage }) => {
            const session = await (await fetch("/api/session/")).json();
            const response = await fetch(`${url}outages/${outage.id}/`, {
                method: "PUT",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": session.csrf_token,
                },
                body: JSON.stringify({
                    kind: "inverter",
                    title: "Inverter outage changed elsewhere",
                    starts_at: outage.starts_at,
                    effect: "plant_stopped",
                    expected_revision: outage.revision,
                }),
            });
            return response.status;
        },
        { url: plantUrl, outage: reported },
    );
    expect(changedMeanwhile).toBe(200);
    const stale = page.waitForResponse(
        (response) =>
            response.request().method() === "PUT" &&
            response.url().endsWith(`/outages/${reported.id}/`),
    );
    await page.getByRole("button", { name: "Save", exact: true }).click();
    expect((await stale).status()).toBe(409);
    await expect(
        page.getByText(
            "Title: Browser inverter outage → Inverter outage changed elsewhere",
        ),
    ).toBeVisible();
    await expect(page.getByLabel("Start", { exact: true })).toHaveValue(
        outageTimes.edited,
    );
    const applied = page.waitForResponse(
        (response) =>
            response.request().method() === "PUT" &&
            response.url().endsWith(`/outages/${reported.id}/`),
    );
    await page.getByRole("button", { name: "Save", exact: true }).click();
    expect((await applied).status()).toBe(200);
    await expect(
        page.getByRole("heading", { name: "Browser inverter outage" }),
    ).toBeVisible();
    // Nothing is asked on the day of recording, so the record's own action ends the stop.
    await page
        .getByRole("button", { name: "Production resumed", exact: true })
        .click();
    await page.getByLabel("End", { exact: true }).fill(outageTimes.ends);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Ended", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect(
        page.locator(".day-total").getByText("Daily total", { exact: true }),
    ).toBeVisible();
    await expect(
        page
            .locator(".day-total")
            .getByText("If the outage ends", { exact: true }),
    ).toHaveCount(0);
    await expectDaylightForecastFile();
    await page
        .getByLabel("Day", { exact: true })
        .fill(process.env.BROWSER_TODAY!);
    await expectTableRows(
        process.env.BROWSER_TODAY!,
        "Hourly values",
        expectedTodayRows,
    );
    await expect(
        page.getByText(
            shownDay(process.env.BROWSER_TODAY!, process.env.BROWSER_TODAY),
            { exact: true },
        ),
    ).toBeVisible();
    const dayTotals = page.locator(".day-totals");
    const forecastTime = dayTotals.getByText(/^(Prepared |Weather data: )/);
    const updatedTag = dayTotals.locator(".tag", { hasText: /^Updated / });
    await expect(forecastTime.or(updatedTag).first()).toBeVisible();
    await expect(page.getByText(/^Model: /)).toHaveCount(0);
    await expect(
        page.getByText("No forecast for this day.", { exact: true }),
    ).toHaveCount(0);
    await expect(page.getByText("configuration_unavailable")).toHaveCount(0);
    await page
        .getByLabel("Day", { exact: true })
        .fill(process.env.BROWSER_DATE!);
    await expectTableRows(
        process.env.BROWSER_DATE!,
        "Hourly values",
        expectedDateRows,
    );

    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(page).toHaveURL(/\/production\//);
    await expect(page.getByLabel("EPİAŞ plant ID")).toHaveCount(0);
    await expect(
        page.getByRole("button", {
            name: /Connect EPİAŞ|Edit connection|Disconnect collection/,
        }),
    ).toHaveCount(0);
    await page
        .getByLabel("Day", { exact: true })
        .fill(process.env.BROWSER_HISTORY_DATE!);
    const productionTable = page.getByRole("table", {
        name: "Actual production values",
    });
    const editedHour = productionTable.getByRole("row").filter({
        has: page.getByRole("rowheader", {
            name: "10:00–11:00",
            exact: true,
        }),
    });
    const historyDay = new Intl.DateTimeFormat("en-GB", {
        dateStyle: "long",
        timeZone: "UTC",
    }).format(new Date(process.env.BROWSER_HISTORY_DATE!));
    const energyLabel = `Actual production for 10:00–11:00 (MWh) · ${historyDay}`;
    async function saveProduction(value: string) {
        await editedHour
            .getByRole("button", { name: "Edit 10:00–11:00", exact: true })
            .click();
        await page
            .getByLabel(energyLabel, {
                exact: true,
            })
            .fill(value);
        const saved = page.waitForResponse(
            (response) =>
                response.request().method() === "POST" &&
                response.url().endsWith("/production/changes/"),
        );
        await page.getByRole("button", { name: "Save", exact: true }).click();
        expect((await saved).status()).toBe(200);
        await expect(
            page.getByLabel(energyLabel, {
                exact: true,
            }),
        ).toHaveCount(0);
    }
    await page
        .getByRole("button", { name: "Enter values by hand", exact: true })
        .click();
    await saveProduction("1.25");
    await expect(editedHour).toContainText("1.25");
    await saveProduction("2.5");
    await expect(editedHour).toContainText("2.5");
    await editedHour
        .getByRole("button", { name: "Edit 10:00–11:00", exact: true })
        .click();
    const reverted = page.waitForResponse(
        (response) =>
            response.request().method() === "POST" &&
            response.url().endsWith("/production/changes/"),
    );
    await page
        .getByRole("button", {
            name: "Remove entered value for 10:00–11:00",
            exact: true,
        })
        .click();
    expect((await reverted).status()).toBe(200);
    await expect(editedHour).not.toContainText("2.5");
    await saveProduction("1.25");
    await page.getByRole("checkbox", { name: "Show full day" }).check();
    const productionDownload = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download Excel", exact: true })
        .click();
    const exportedProduction = await readFile(
        await (await productionDownload).path(),
    );
    await page.getByRole("button", { name: "Upload production file" }).click();
    await page.locator("#production-import input").setInputFiles({
        name: "production-export.xlsx",
        mimeType:
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        buffer: exportedProduction,
    });
    await expect(page.getByText("Reading your file…")).toBeVisible();
    await page
        .locator("#production-import")
        .getByRole("button", { name: "Cancel", exact: true })
        .click();
    await expect(page.getByText("Upload cancelled.")).toBeVisible();
    await page.screenshot({
        path: testInfo.outputPath("production-desktop.png"),
        fullPage: true,
    });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(editedHour).toContainText("1.25");
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    await page
        .locator(".production-workspace")
        .screenshot({ path: testInfo.outputPath("production-mobile.png") });
    const productionA11y = await accessibilityViolations(page);
    expect(productionA11y).toEqual([]);
    await page.setViewportSize({ width: 1440, height: 1100 });
    await page.reload();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(page).toHaveURL(/\/production\//);
    await page
        .getByLabel("Day", { exact: true })
        .fill(process.env.BROWSER_HISTORY_DATE!);
    await expect(editedHour).toContainText("1.25");

    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    const reminders = page.getByRole("region", {
        name: "Forecast email",
        exact: true,
    });
    const savedReminders = page
        .getByRole("heading", { name: "Who sees what", exact: true })
        .locator("xpath=..");
    const reviewDialog = page.getByRole("dialog", {
        name: "Show these addresses to every recipient?",
        exact: true,
    });
    async function saveShownReminders(hidden: string) {
        const previewed = page.waitForResponse(
            (response) =>
                response.request().method() === "POST" &&
                response.url().endsWith("/reminders/preview/"),
        );
        await page.getByRole("button", { name: "Save", exact: true }).click();
        const preview = await previewed;
        expect(preview.status()).toBe(200);
        const { disclosure } = (await preview.json()) as { disclosure: string };
        await expect(reviewDialog).toBeVisible();
        await expect(
            reviewDialog.getByText(hidden, { exact: true }),
        ).toBeVisible();
        await expect(
            reviewDialog.getByText("No address will appear in To or Cc.", {
                exact: true,
            }),
        ).toBeVisible();
        const saved = page.waitForResponse(
            (response) =>
                response.request().method() === "PUT" &&
                response.url().endsWith("/reminders/"),
        );
        const reread = page.waitForResponse(
            (response) =>
                response.request().method() === "GET" &&
                response.url().endsWith("/reminders/"),
        );
        await reviewDialog
            .getByRole("button", { name: "Save and show addresses" })
            .click();
        const write = await saved;
        expect(write.status()).toBe(200);
        expect(write.request().postDataJSON()).toMatchObject({ disclosure });
        expect((await reread).status()).toBe(200);
        await expect(reviewDialog).toHaveCount(0);
        await expect(
            reminders.getByText("Saved.", { exact: true }),
        ).toBeVisible();
    }
    await page.getByLabel("Send forecast email for this plant").check();
    await page.getByLabel("Hide recipients from each other").uncheck();
    await expect(page.getByLabel("Send time")).toHaveValue("09:00");
    await page.getByLabel("Do not send again").check();
    await page
        .getByLabel("Email address 1", { exact: true })
        .fill("member@example.com");
    await saveShownReminders("Bcc: 1 recipient");
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue("member@example.com");
    await expect(reminders).toContainText("Recipients (1 of at most 5)");
    await expect(savedReminders).toContainText("Bcc: 1 recipient");
    await page
        .getByLabel("Email address 1", { exact: true })
        .fill("forecast-one@example.test");
    await page.getByRole("button", { name: "Add address" }).click();
    await page
        .getByLabel("Email address 2", { exact: true })
        .fill("forecast-two@example.test");
    await saveShownReminders("Bcc: 2 recipients");
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue("forecast-one@example.test");
    await expect(
        page.getByLabel("Email address 2", { exact: true }),
    ).toHaveValue("forecast-two@example.test");
    await expect(reminders).toContainText("Recipients (2 of at most 5)");
    await expect(savedReminders).toContainText("Bcc: 2 recipients");
    await expect(
        savedReminders.getByText(
            "All recipients are hidden: the email shows no recipient address.",
            { exact: true },
        ),
    ).toBeVisible();
    await page.reload();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue("forecast-one@example.test");
    await expect(
        page.getByLabel("Email address 2", { exact: true }),
    ).toHaveValue("forecast-two@example.test");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({
        path: testInfo.outputPath("reminders-mobile.png"),
        fullPage: true,
    });
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    const mobileA11y = await accessibilityViolations(page);
    expect(
        mobileA11y.filter(
            (item) => item.impact === "critical" || item.impact === "serious",
        ),
    ).toEqual([]);
    await page.setViewportSize({ width: 1280, height: 900 });
    const childDeleteStatus = await page.evaluate(async (url) => {
        const session = await (await fetch("/api/session/")).json();
        const response = await fetch(url, {
            method: "DELETE",
            headers: { "X-CSRFToken": session.csrf_token },
        });
        return response.status;
    }, plantUrl);
    expect(childDeleteStatus).toBe(405);
    await page
        .getByRole("button", { name: "← All plants", exact: true })
        .click();
    await page.getByRole("link", { name: /Browser plant/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Delete plant", exact: true })
        .click();
    const siteDeleted = page.waitForResponse(
        (response) =>
            response.request().method() === "DELETE" &&
            new URL(response.url()).pathname ===
                `/api/tenants/${tenantId}/regions/${createdPlant.region_id}/`,
    );
    await page.getByRole("button", { name: "Delete", exact: true }).click();
    expect((await siteDeleted).status()).toBe(204);
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("link", { name: /Browser plant/ })).toHaveCount(
        0,
    );
    await page
        .getByRole("button", { name: "Deleted plants", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Restore Browser plant" }),
    ).toBeVisible();
    await page.screenshot({
        path: testInfo.outputPath("recycle-bin-desktop.png"),
        fullPage: true,
    });
    await page.getByRole("button", { name: "Restore Browser plant" }).click();
    await expect(
        page.getByText("Browser plant restored.", { exact: true }),
    ).toBeVisible();
    await page
        .getByRole("navigation", { name: "Main navigation" })
        .getByRole("button", { name: "Plants", exact: true })
        .click();
    await page.getByRole("link", { name: /Browser plant/ }).click();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(page).toHaveURL(/\/production\//);
    await page
        .getByLabel("Day", { exact: true })
        .fill(process.env.BROWSER_HISTORY_DATE!);
    await expect(editedHour).toContainText("1.25");
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page.getByRole("radio", { name: "On the ground, fixed" }).check();
    await page.getByLabel("Production start date").fill("2024-12-31");
    await page.getByLabel("Inverter capacity (MW AC, optional)").fill("100");
    const configurationSaved = page.waitForResponse(
        (response) =>
            response.request().method() === "PUT" &&
            new URL(response.url()).pathname === plantUrl,
    );
    await page.getByRole("button", { name: "Save technical details" }).click();
    expect((await configurationSaved).ok()).toBeTruthy();
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    await page.reload();
    await expect(
        page.getByRole("radio", { name: "On the ground, fixed" }),
    ).toBeChecked();
    await expect(page.getByLabel("Production start date")).toHaveValue(
        "2024-12-31",
    );
    await expect(
        page.getByLabel("Inverter capacity (MW AC, optional)"),
    ).toHaveValue("100");
    const seededRegime = await page.evaluate(async (url) => {
        const session = await (await fetch("/api/session/")).json();
        const response = await fetch(`${url}regime/`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": session.csrf_token,
            },
            body: JSON.stringify({
                operation: "correct",
                revision: 1,
                entry: 1,
                first_day: "2024-12-31",
                licence_kind: "licensed",
                licence_power_mwe: 50,
                seller: "aggregator",
                scheme: "yekdem",
                grid_level: "transmission",
            }),
        });
        return { status: response.status, body: await response.json() };
    }, plantUrl);
    expect(seededRegime.status).toBe(200);
    await page.reload();
    await page
        .getByRole("button", { name: "Licence and sales", exact: true })
        .click();
    await page.getByRole("button", { name: "Fix this entry" }).click();
    await page.getByLabel("Applies from").fill("2024-12-30");
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    const readBack = await page.evaluate(
        async ({ tId, rId }) => {
            const sites = await (
                await fetch(`/api/tenants/${tId}/sites/`)
            ).json();
            return sites.results.find((site: { id: number }) => site.id === rId)
                ?.plant?.regime?.rows?.[0];
        },
        { tId: tenantId, rId: createdPlant.region_id },
    );
    expect(readBack).toMatchObject({
        first_day: "2024-12-30",
        licence_power_mwe: 50,
        scheme: "yekdem",
        grid_level: "transmission",
    });
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(page).toHaveURL(/\/production\//);
    await page.getByRole("button", { name: "Comparison", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Comparison", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Loading…")).toHaveCount(0);
    await page.screenshot({
        path: testInfo.outputPath("forecast-performance-desktop.png"),
        fullPage: true,
    });
});
