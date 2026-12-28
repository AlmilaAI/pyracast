import { readFileSync } from "node:fs";
import path from "node:path";
import { expect, test } from "@playwright/test";
import { OTHER_FIGURE } from "../src/features/forecast/panel/model";
import { forecastIssue } from "./support/forecast-series";
import { instant } from "./support/test";
import { savedDatabase } from "./support/worker-database";
import { loadScript, SCOPE } from "./support/worker-script";
import { defaultDisplayUnits } from "./support/workspace";

const WORKER = "../public/app/sw.js";
const NOW = instant.getTime();
const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const ORIGIN = new URL(SCOPE).origin;
const KEY = { tenant: 3, site: 5, plant: 8 };

const MESSAGES = {
    en: JSON.parse(
        readFileSync(
            path.resolve(__dirname, "../messages/en/forecast.json"),
            "utf8",
        ),
    ).Forecast as Record<string, string>,
    tr: JSON.parse(
        readFileSync(
            path.resolve(__dirname, "../messages/tr/forecast.json"),
            "utf8",
        ),
    ).Forecast as Record<string, string>,
};

const STALE_PHRASES = [
    "Without full outage",
    "With full outage",
    "With planned full outage",
    "Tam kesinti olmadan",
    "Tam kesinti dahil",
    "Planlı tam kesinti dahil",
    "An estimated scenario holds only a declared full outage",
];

async function renderOfflineDay(
    language: "en" | "tr",
    overrides: Record<string, unknown>,
) {
    const database = savedDatabase({
        records: {
            holder: {
                user: 7,
                language,
                session: "tag-1",
                active: true,
                confirmedAt: NOW - DAY,
                removal: "0123456789abcdef0123456789abcdef",
                retryAt: null,
            },
            plants: [
                {
                    ...KEY,
                    name: "North field",
                    workspace: "Solar Co",
                    openedAt: NOW - 2 * HOUR,
                    attemptedAt: NOW - 3 * HOUR,
                    refreshedAt: NOW - 3 * HOUR,
                    displayUnits: defaultDisplayUnits,
                },
            ],
            days: [
                {
                    ...KEY,
                    kind: "forecast",
                    date: "2026-11-11",
                    timezone: "UTC",
                    freshness: "fresh",
                    stale_reason: null,
                    unavailable_reason: null,
                    issue: forecastIssue,
                    total_mwh: 12.5,
                    partial: false,
                    affected: null,
                    rows: [
                        {
                            start: "2026-11-11T09:00:00Z",
                            end: "2026-11-11T10:00:00Z",
                            mwh: 6.25,
                            affected_mwh: null,
                        },
                        {
                            start: "2026-11-11T10:00:00Z",
                            end: "2026-11-11T11:00:00Z",
                            mwh: 6.25,
                            affected_mwh: null,
                        },
                    ],
                    ...overrides,
                },
            ],
        },
    });
    const worker = loadScript(WORKER, {
        database,
        now: NOW,
        zone: "Europe/Istanbul",
    });
    const { answer } = await worker.navigate({
        url: `${ORIGIN}/app/w/3/plants/5/forecast/?date=2026-11-11`,
        mode: "same-origin",
        display: "installed",
    });
    expect(answer).toBeDefined();
    return answer!.text();
}

test("sw.js offline forecast texts match web/messages/{en,tr}/forecast.json and drop stale full-outage labels", async () => {
    const source = readFileSync(
        path.resolve(__dirname, "../public/app/sw.js"),
        "utf8",
    );
    for (const phrase of STALE_PHRASES) {
        expect(source).not.toContain(phrase);
    }

    for (const language of ["en", "tr"] as const) {
        const msg = MESSAGES[language];
        const primary = msg.forecast!;

        for (const [assumption, messageKey] of Object.entries(OTHER_FIGURE)) {
            const expectedOther = msg[messageKey]!;
            const html = await renderOfflineDay(language, {
                affected: {
                    status: assumption,
                    total_mwh: 20.0,
                    partial: false,
                },
                rows: [
                    {
                        start: "2026-11-11T09:00:00Z",
                        end: "2026-11-11T10:00:00Z",
                        mwh: 6.25,
                        affected_mwh: 10.0,
                    },
                    {
                        start: "2026-11-11T10:00:00Z",
                        end: "2026-11-11T11:00:00Z",
                        mwh: 6.25,
                        affected_mwh: 10.0,
                    },
                ],
            });
            expect(html).toContain(`<span>${primary}</span>`);
            expect(html).toContain(`<span>${expectedOther}</span>`);
            expect(html).toContain(`<th scope="col">${primary} (MWh)</th>`);
            expect(html).toContain(
                `<th scope="col">${expectedOther} (MWh)</th>`,
            );
        }

        const unknownHtml = await renderOfflineDay(language, {
            affected: {
                status: "unknown_impact",
                total_mwh: null,
                partial: false,
            },
            outage_unknown: true,
        });
        expect(unknownHtml).toContain(msg.unknownImpact!);
        expect(unknownHtml).not.toContain("Without an outage");
        expect(unknownHtml).not.toContain("Kesintisiz");

        const statusHtml = await renderOfflineDay(language, {
            calculated_afterwards: true,
            provisional_record_days: 5,
            forecast_basis: {
                latest_usable_production_day: "2026-11-01",
            },
        });
        expect(statusHtml).toContain(msg.calculated_afterwards!);
        expect(statusHtml).toContain(
            msg.provisionalForecast!.replace("{days}", "5"),
        );
        expect(statusHtml).toContain(msg.forecastEmailLater!);
        expect(statusHtml).toContain(msg.latestUsableProductionStale!);
    }
});
