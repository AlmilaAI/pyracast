import { readFileSync } from "node:fs";
import path from "node:path";
import { expect, test } from "@playwright/test";
import { OTHER_FIGURE } from "../src/features/forecast/panel/model";
import { forecastIssue } from "./support/forecast-series";
import { instant } from "./support/test";
import { savedDatabase } from "./support/worker-database";
import { loadScript, SCOPE } from "./support/worker-script";
import { defaultDisplayUnits, unlicensed800KwUnits } from "./support/workspace";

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
    displayUnits = defaultDisplayUnits,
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
                    displayUnits,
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

test("legacy unknown_impact record does not mislabel incomplete production as uninterrupted", async () => {
    for (const language of ["en", "tr"] as const) {
        const msg = MESSAGES[language];
        const html = await renderOfflineDay(language, {
            total_mwh: 836,
            affected: {
                status: "unknown_impact",
                total_mwh: 684,
                partial: true,
            },
            rows: [
                {
                    start: "2026-11-11T09:00:00Z",
                    end: "2026-11-11T10:00:00Z",
                    mwh: 418,
                    affected_mwh: 342,
                },
                {
                    start: "2026-11-11T10:00:00Z",
                    end: "2026-11-11T11:00:00Z",
                    mwh: 418,
                    affected_mwh: 342,
                },
            ],
        });
        expect(html).toContain(msg.unknownImpact!);
        expect(html).not.toContain("684");
        expect(html).not.toContain(msg.withoutOutage!);
        expect(html).not.toContain(
            `<th scope="col">${msg.forecast!} (MWh)</th>`,
        );
    }
});

test("fresh full-stop offline record suppresses whole-plant-in-service assumption and keeps partial note outside stop", async () => {
    const fullStopWhole = await renderOfflineDay("en", {
        total_mwh: 0,
        full_stop: true,
        affected: { status: "outage_over", total_mwh: 836, partial: false },
        assumed_state: {
            whole_plant: true,
            panels_mwp: 92,
            station_count: 10,
            stations_in_service: 10,
            since: null,
        },
        forecast_basis: {
            panel_capacity_mwp: 92,
            limit_mw: 80,
            limit_kind: "export_limit",
            measurement_basis: "net_export",
            history_from: "2026-10-01",
            history_through: "2026-11-10",
            meter_days: 40,
            configuration_assumed: false,
            simulated: false,
            latest_usable_production_day: "2026-11-10",
        },
        rows: [
            {
                start: "2026-11-11T09:00:00Z",
                end: "2026-11-11T10:00:00Z",
                mwh: 0,
                affected_mwh: 418,
            },
            {
                start: "2026-11-11T10:00:00Z",
                end: "2026-11-11T11:00:00Z",
                mwh: 0,
                affected_mwh: 418,
            },
        ],
    });
    expect(fullStopWhole).toContain("<strong>0.00 <span>MWh</span></strong>");
    expect(fullStopWhole).toContain("<strong>836.00 <span>MWh</span></strong>");
    expect(fullStopWhole).toContain("If the outage ends");
    expect(fullStopWhole).not.toContain("whole plant in service");
    expect(fullStopWhole).toContain("Panel capacity: 92 MWp");

    const fullStopPartial = await renderOfflineDay("en", {
        total_mwh: 0,
        full_stop: true,
        affected: { status: "outage_over", total_mwh: 500, partial: false },
        assumed_state: {
            whole_plant: false,
            panels_mwp: 60,
            station_count: 10,
            stations_in_service: 6,
            since: null,
        },
        rows: [
            {
                start: "2026-11-11T09:00:00Z",
                end: "2026-11-11T10:00:00Z",
                mwh: 0,
                affected_mwh: 250,
            },
            {
                start: "2026-11-11T10:00:00Z",
                end: "2026-11-11T11:00:00Z",
                mwh: 0,
                affected_mwh: 250,
            },
        ],
    });
    expect(fullStopPartial).toContain("Apart from the recorded full outage");
    expect(fullStopPartial).toContain("60 MWp of panel capacity in service");
});

test("saved grid limits retain zero export and the lifting time", async () => {
    for (const language of ["tr", "en"] as const) {
        for (const units of [defaultDisplayUnits, unlicensed800KwUnits]) {
            const html = await renderOfflineDay(
                language,
                {
                    day_outages: [0, 24.999, 0.004].map((grid_limit_mw) => ({
                        effect: "grid_limit",
                        starts_at: "2026-11-11T10:00:00Z",
                        ends_at: "2026-11-11T13:00:00Z",
                        grid_limit_mw,
                    })),
                },
                units,
            );
            expect(html).toContain(
                language === "tr" ? "Veriş yok" : "No export",
            );
            expect(html).not.toContain(
                language === "tr"
                    ? "Şebeke sınırı Veriş yok"
                    : "Grid limit No export",
            );
            const label = language === "tr" ? "Şebeke sınırı" : "Grid limit";
            for (const amount of [24.999, 0.004]) {
                expect(html).toContain(
                    `${label} ${(amount * units.scale).toLocaleString(language)} ${units.scale === 1 ? "MW" : "kW"} AC`,
                );
            }
            expect(html).toContain("13:00");
        }
    }
});
