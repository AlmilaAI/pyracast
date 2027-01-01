import type { Page } from "@playwright/test";
import {
    isLatestUsableProductionStale,
    LATEST_USABLE_PRODUCTION_WARNING_DAYS,
} from "@/features/forecast/panel/latest-usable-production";
import { expect, test } from "./support/test";
import {
    accountWith,
    answer,
    defaultDisplayUnits,
    mockApi,
    paged,
    plant,
    reasonFor,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import { plantPath } from "./support/forecast-series";
import { savedDatabase } from "./support/worker-database";
import { loadScript, SCOPE } from "./support/worker-script";

const WORKER = "../public/app/sw.js";
const FORECAST_DATE = "2026-12-22";
const PAST_DATE = "2026-12-15";
const NOW = "2026-12-21T09:00:00Z";
const CHUNKS = "**/_next/static/**/*.js";

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: "ignoreErrors" });
});

async function holdScriptChunk(page: Page, matches: (body: string) => boolean) {
    let reach!: () => void;
    const reached = new Promise<void>((resolve) => {
        reach = resolve;
    });
    let settle!: () => void;
    const settled = new Promise<void>((resolve) => {
        settle = resolve;
    });
    let active = true;
    await page.route(CHUNKS, async (route) => {
        if (!active) {
            await route.fallback();
            return;
        }
        const response = await route.fetch();
        const body = await response.text();
        if (active && matches(body)) {
            reach();
            await settled;
        }
        await route.fulfill({ response, body });
    });
    return {
        reached,
        release: () => {
            active = false;
            settle();
        },
    };
}

async function setupApp(
    page: Page,
    {
        role = "admin",
        language = "en",
        measurementBasis = "ac_generation",
        marketCode = null,
        supportVisitEditing,
    }: {
        role?: "admin" | "viewer";
        language?: "en" | "tr";
        measurementBasis?: "ac_generation" | "net_export";
        marketCode?: { code: string; registered_name: string } | null;
        supportVisitEditing?: boolean;
    } = {},
) {
    await page.clock.setFixedTime(new Date(NOW));
    const account = await mockApi(page);
    const support = supportVisitEditing !== undefined;
    account.current = accountWith({
        language_preference: language,
        is_platform_account: support,
        can_admin: support,
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language,
                ...(support
                    ? {
                          support: {
                              visit_id: 5,
                              tenant_id: 1,
                              workspace: "Sunfield Energy",
                              editing: supportVisitEditing,
                              ends_at: "2099-01-01T00:00:00Z",
                          },
                      }
                    : {}),
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    const configuredPlant = {
        ...plant,
        market_code: marketCode,
        current_configuration: {
            ...plant.current_configuration,
            measurement_basis: measurementBasis,
        },
        parameters: {
            ...plant.parameters,
            measurement_basis: measurementBasis,
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([
                    {
                        ...region,
                        plant: configuredPlant,
                        reminder: null,
                    },
                ]),
            ),
        }),
    );
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/outages/**`,
        (route) => route.fulfill({ json: paged([]) }),
    );
    return account;
}

function basisPayload(
    latestUsableDay: string | null,
    {
        measurementBasis = "ac_generation",
        simulated = false,
    }: {
        measurementBasis?: "ac_generation" | "net_export";
        simulated?: boolean;
    } = {},
) {
    return {
        panel_capacity_mwp: 1.2,
        limit_mw: 1.0,
        limit_kind:
            measurementBasis === "ac_generation"
                ? ("inverter_capacity" as const)
                : ("export_limit" as const),
        measurement_basis: measurementBasis,
        history_from: "2026-06-01",
        history_through: "2026-12-20",
        meter_days: 150,
        simulated,
        configuration_assumed: simulated ? false : null,
        latest_usable_production_day: latestUsableDay,
    };
}

function forecastWithLatestProduction(
    latestUsableDay: string | null,
    measurementBasis: "ac_generation" | "net_export" = "ac_generation",
    {
        date = FORECAST_DATE,
        forecastUpdate,
        provisionalRecordDays = null,
        oldProductionDay = null,
        productionByUpload = oldProductionDay !== null,
        hasConfirmedFile = false,
    }: {
        date?: string;
        oldProductionDay?: string | null;
        productionByUpload?: boolean;
        hasConfirmedFile?: boolean;
        provisionalRecordDays?: number | null;
        forecastUpdate?: {
            state: "none" | "updated" | "updating" | "failed";
            updated_at: string | null;
        };
    } = {},
) {
    return answer("PlantForecastOutput", {
        date,
        timezone: region.timezone,
        freshness: "fresh",
        issue: {
            slot_at: "2026-12-21T05:40:00Z",
            issued_at: "2026-12-21T05:45:00Z",
        },
        forecast_reasons: [],
        forecast_basis: basisPayload(latestUsableDay, { measurementBasis }),
        provisional_record_days: provisionalRecordDays,
        production_by_upload: productionByUpload,
        has_confirmed_file: hasConfirmedFile,
        old_production_day: oldProductionDay,
        ...(forecastUpdate ? { forecast_update: forecastUpdate } : {}),
        result: {
            complete: true,
            energy_mwh: 4.2,
            resolution_minutes: 60,
            intervals: [
                {
                    start: `${date}T08:00:00Z`,
                    end: `${date}T09:00:00Z`,
                    mean_power_mw: 2.1,
                    energy_mwh: 2.1,
                },
                {
                    start: `${date}T09:00:00Z`,
                    end: `${date}T10:00:00Z`,
                    mean_power_mw: 2.1,
                    energy_mwh: 2.1,
                },
            ],
        },
        retrospective: null,
    });
}

function retrospectiveWithLatestProduction(
    latestUsableDay: string | null,
    {
        date = PAST_DATE,
        measurementBasis = "ac_generation",
    }: {
        date?: string;
        measurementBasis?: "ac_generation" | "net_export";
    } = {},
) {
    return answer("PlantForecastOutput", {
        date,
        timezone: region.timezone,
        freshness: "fresh",
        issue: null,
        forecast_reasons: [],
        forecast_basis: null,
        result: null,
        retrospective: {
            complete: true,
            energy_mwh: 3.8,
            resolution_minutes: 60,
            assumed_state: null,
            forecast_basis: basisPayload(latestUsableDay, {
                measurementBasis,
                simulated: true,
            }),
            intervals: [
                {
                    start: `${date}T08:00:00Z`,
                    end: `${date}T09:00:00Z`,
                    mean_power_mw: 1.9,
                    energy_mwh: 1.9,
                },
                {
                    start: `${date}T09:00:00Z`,
                    end: `${date}T10:00:00Z`,
                    mean_power_mw: 1.9,
                    energy_mwh: 1.9,
                },
            ],
        },
    });
}

async function openForecast(page: Page, date = FORECAST_DATE) {
    await page.goto(`${plantPath}/forecast/?date=${date}`);
    await expect(page.locator("section.panel h2").first()).toBeVisible();
}

async function savedForecastHtml(
    language: "en" | "tr",
    latestUsableDay: string | null,
    provisionalRecordDays: number | null = null,
) {
    const database = savedDatabase({
        records: {
            marks: [["on", 1]],
            holder: {
                user: 1,
                language,
                session: "s1",
                active: true,
                confirmedAt: Date.parse(NOW),
                removal: "a".repeat(32),
                retryAt: null,
            },
            plants: [
                {
                    tenant: 1,
                    site: 10,
                    plant: 100,
                    name: "Roof Plant",
                    workspace: "Sunfield Energy",
                    timezone: region.timezone,
                    readOn: "2026-12-21",
                    displayUnits: defaultDisplayUnits,
                    openedAt: Date.parse(NOW),
                    attemptedAt: Date.parse(NOW),
                    refreshedAt: Date.parse(NOW),
                },
            ],
            days: [
                {
                    tenant: 1,
                    site: 10,
                    plant: 100,
                    kind: "forecast",
                    date: FORECAST_DATE,
                    timezone: region.timezone,
                    freshness: "fresh",
                    stale_reason: null,
                    unavailable_reason: null,
                    rule: "latest",
                    issue: {
                        slot_at: "2026-12-21T05:40:00Z",
                        issued_at: "2026-12-21T05:45:00Z",
                    },
                    updated_at: null,
                    total_mwh: 4.2,
                    partial: false,
                    affected: null,
                    assumed_state: null,
                    forecast_basis: basisPayload(latestUsableDay),
                    provisional_record_days: provisionalRecordDays,
                    rows: [
                        {
                            start: `${FORECAST_DATE}T08:00:00Z`,
                            end: `${FORECAST_DATE}T09:00:00Z`,
                            mwh: 2.1,
                            affected_mwh: null,
                        },
                    ],
                },
            ],
        },
    });
    const worker = loadScript(WORKER, {
        database,
        now: Date.parse(NOW),
    });
    const { answer: response } = await worker.navigate({
        url: `${SCOPE}w/1/plants/10/forecast/?date=${FORECAST_DATE}`,
    });
    expect(response).toBeDefined();
    return response!.text();
}

test("latest usable production staleness threshold is strictly greater than 5 days", () => {
    expect(LATEST_USABLE_PRODUCTION_WARNING_DAYS).toBe(5);
    expect(isLatestUsableProductionStale("2026-12-22", "2026-12-20")).toBe(
        false,
    );
    expect(isLatestUsableProductionStale("2026-12-22", "2026-12-17")).toBe(
        false,
    );
    expect(isLatestUsableProductionStale("2026-12-22", "2026-12-16")).toBe(
        true,
    );
    expect(isLatestUsableProductionStale("2026-12-22", null)).toBe(false);
    expect(isLatestUsableProductionStale("2026-12-22", "2026-02-30")).toBe(
        false,
    );
});

test("recent production omits latest usable production in EN and TR and keeps exact 5-day boundary calm", async ({
    page,
}) => {
    for (const [language, latestDay] of [
        ["en", "2026-12-17"],
        ["tr", "2026-12-19"],
    ] as const) {
        await setupApp(page, { language });
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) =>
                route.fulfill({
                    json: forecastWithLatestProduction(latestDay),
                }),
        );
        await openForecast(page);
        await expect(
            page.locator('[data-latest-usable-production="current"]'),
        ).toHaveCount(0);
        await expect(
            page.locator('[data-latest-usable-production="warning"]'),
        ).toHaveCount(0);
    }
});

test("stale production shows exact localized date and warning notice with role and plant gating", async ({
    page,
}) => {
    // Workspace admin on file-upload plant (TR)
    await setupApp(page, {
        role: "admin",
        language: "tr",
        measurementBasis: "ac_generation",
        marketCode: null,
    });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) =>
            route.fulfill({ json: forecastWithLatestProduction("2026-12-01") }),
    );
    await page.setViewportSize({ width: 390, height: 844 });
    await openForecast(page);
    const trWarning = page.locator('[data-latest-usable-production="warning"]');
    await expect(trWarning).toBeVisible();
    await expect(trWarning).toContainText(
        "Son kullanılabilir üretim: 1 Aralık 2026",
    );
    await expect(trWarning).toContainText(
        "Tahmin o tarihe kadarki üretimle düzeltiliyor. Yeni üretim verisi gelene kadar doğruluğu azalabilir.",
    );
    const trLink = trWarning.getByRole("link", {
        name: "Üretim dosyası yükle",
    });
    await expect(trLink).toBeVisible();
    await expect(trLink).toHaveAttribute(
        "href",
        `/app/w/1/plants/${region.id}/production/#production-import`,
    );
    await expect(
        page.locator('[data-latest-usable-production="current"]'),
    ).toHaveCount(0);
    const overflow = await page.evaluate(
        () =>
            document.documentElement.scrollWidth -
            document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);

    // Viewer on file-upload plant (EN) -> no import link
    await setupApp(page, {
        role: "viewer",
        language: "en",
        measurementBasis: "ac_generation",
        marketCode: null,
    });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) =>
            route.fulfill({ json: forecastWithLatestProduction("2026-12-16") }),
    );
    await openForecast(page);
    const viewerWarning = page.locator(
        '[data-latest-usable-production="warning"]',
    );
    await expect(viewerWarning).toBeVisible();
    await expect(viewerWarning).toContainText(
        "Latest usable production: 16 Dec 2026",
    );
    await expect(viewerWarning).toContainText(
        "The forecast is corrected with production up to that day. Until newer data arrives, it can become less accurate.",
    );
    await expect(viewerWarning.getByRole("link")).toHaveCount(0);

    // Workspace admin on market-connected plant -> no import link
    await setupApp(page, {
        role: "admin",
        language: "en",
        measurementBasis: "net_export",
        marketCode: {
            code: "40W000000000001A",
            registered_name: "Sunfield SPP",
        },
    });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) =>
            route.fulfill({
                json: forecastWithLatestProduction("2026-12-01", "net_export"),
            }),
    );
    await openForecast(page);
    const meteredWarning = page.locator(
        '[data-latest-usable-production="warning"]',
    );
    await expect(meteredWarning).toBeVisible();
    await expect(meteredWarning).toContainText(
        "Latest usable production: 1 Dec 2026",
    );
    await expect(meteredWarning.getByRole("link")).toHaveCount(0);
});

const oldRecordText = {
    en: {
        record: "The last production record is from 1 December.",
        advice: "Upload a new file to keep the forecast close.",
        link: "Upload production file",
    },
    tr: {
        record: "Son üretim kaydı 1 Aralık.",
        advice: "Yeni dosyayı yüklerseniz tahmin yeniden güçlenir.",
        link: "Üretim dosyası yükle",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    test(`an old production record asks for a new file in one line in ${language}`, async ({
        page,
    }) => {
        const { record, advice, link } = oldRecordText[language];
        await page.setViewportSize({ width: 390, height: 844 });
        for (const role of ["admin", "viewer"] as const) {
            await setupApp(page, { role, language });
            await page.route(
                `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
                (route) =>
                    route.fulfill({
                        json: forecastWithLatestProduction(
                            "2026-12-01",
                            "ac_generation",
                            { oldProductionDay: "2026-12-01" },
                        ),
                    }),
            );
            await openForecast(page);
            const notice = page.locator("[data-old-production-record]");
            await expect(notice).toHaveText(
                role === "admin" ? `${record} ${advice} ${link}` : record,
            );
            await expect(
                page.locator("[data-latest-usable-production]"),
            ).toHaveCount(0);
            if (role === "admin")
                await expect(notice.getByRole("link")).toHaveAttribute(
                    "href",
                    `/app/w/1/plants/${region.id}/production/#production-import`,
                );
            else await expect(notice.getByRole("link")).toHaveCount(0);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBeLessThanOrEqual(0);
        }
    });
}

for (const language of ["en", "tr"] as const)
    test(`a forecast of a plant above its power says what to check in ${language}`, async ({
        page,
    }) => {
        const { text, readOnly, link } = {
            en: {
                text: "Production is higher than the plant's details allow. Check the panel power (DC), panel direction, meter point and the unit of the production values.",
                readOnly:
                    "Production is higher than the plant's details allow. The workspace administrator needs to check the panel power (DC), panel direction, meter point and the unit of the production values.",
                link: "Open technical details",
            },
            tr: {
                text: "Üretim, santral bilgilerine göre fazla yüksek. Panel gücünü (DC), panel yönünü, ölçüm noktasını ve üretim değerlerinin birimini kontrol edin.",
                readOnly:
                    "Üretim, santral bilgilerine göre fazla yüksek. Çalışma alanı yöneticisinin panel gücünü (DC), panel yönünü, ölçüm noktasını ve üretim değerlerinin birimini kontrol etmesi gerekiyor.",
                link: "Teknik bilgileri aç",
            },
        }[language];
        await page.setViewportSize({ width: 390, height: 844 });
        let warned = true;
        for (const role of ["admin", "viewer"] as const) {
            await setupApp(page, { role, language });
            await page.route(
                `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
                (route) =>
                    route.fulfill({
                        json: {
                            ...forecastWithLatestProduction(
                                "2026-12-19",
                                "ac_generation",
                            ),
                            forecast_reasons: warned
                                ? [reasonFor("production_above_power")]
                                : [],
                        },
                    }),
            );
            await openForecast(page);
            const notice = page.locator(".notice.warning");
            await expect(notice).toHaveText(
                role === "admin" ? `${text} ${link}` : readOnly,
            );
            if (role === "admin")
                await expect(notice.getByRole("link")).toHaveAttribute(
                    "href",
                    `/app/w/1/plants/${region.id}/settings/?view=configuration`,
                );
            else await expect(notice.getByRole("link")).toHaveCount(0);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBeLessThanOrEqual(0);
        }
        warned = false;
        await openForecast(page);
        await expect(page.locator(".notice.warning")).toHaveCount(0);
    });

for (const { language, text, link } of [
    {
        language: "en",
        text: "Production is higher than the recorded outage allows.",
        link: "View in Outages",
    },
    {
        language: "tr",
        text: "Üretim, kayıtlı kesintiye göre fazla yüksek.",
        link: "Kesintilerde gör",
    },
] as const)
    test(`production above what a recorded outage allows leads to the outage in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await setupApp(page, { role: "admin", language });
        const shown = forecastWithLatestProduction(
            "2026-12-19",
            "ac_generation",
        );
        let answer: object = shown;
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) =>
                route.fulfill({
                    json: {
                        ...answer,
                        forecast_reasons: [
                            reasonFor("production_above_outage", null, {
                                actor: "workspace_admin",
                            }),
                        ],
                    },
                }),
        );
        for (const refused of [false, true]) {
            if (refused)
                answer = {
                    ...shown,
                    freshness: "missing",
                    result: null,
                    unavailable_reason: "forecast_unavailable",
                };
            await openForecast(page);
            await expect(page.getByText(text)).toHaveCount(1);
            await expect(
                page.getByRole("link", { name: link }),
            ).toHaveAttribute("href", `/app/w/1/plants/${region.id}/outages/`);
        }
    });

test("a plant that uploads files sees no production warning before its record is old", async ({
    page,
}) => {
    await setupApp(page, { role: "admin", language: "en" });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) =>
            route.fulfill({
                json: forecastWithLatestProduction(
                    "2026-12-08",
                    "ac_generation",
                    { productionByUpload: true },
                ),
            }),
    );
    await openForecast(page);
    await expect(page.getByText(/^(?:Updated|Prepared) /)).toBeVisible();
    await expect(page.locator("[data-latest-usable-production]")).toHaveCount(
        0,
    );
    await expect(page.locator("[data-old-production-record]")).toHaveCount(0);
});

test("support visits gate the import link on write capability in both forecast and retrospective summaries", async ({
    page,
}) => {
    for (const [editing, expectLink] of [
        [false, false],
        [true, true],
    ] as const) {
        await setupApp(page, {
            role: "admin",
            language: "en",
            measurementBasis: "ac_generation",
            marketCode: null,
            supportVisitEditing: editing,
        });
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) => {
                const url = new URL(route.request().url());
                if (url.searchParams.get("date") === PAST_DATE) {
                    return route.fulfill({
                        json: retrospectiveWithLatestProduction("2026-12-03"),
                    });
                }
                return route.fulfill({
                    json: forecastWithLatestProduction("2026-12-01"),
                });
            },
        );

        // Forecast summary
        await openForecast(page, FORECAST_DATE);
        const forecastWarning = page.locator(
            '[data-latest-usable-production="warning"]',
        );
        await expect(forecastWarning).toBeVisible();
        await expect(forecastWarning).toContainText(
            "Latest usable production: 1 Dec 2026",
        );
        await expect(forecastWarning).toContainText(
            "The forecast is corrected with production up to that day. Until newer data arrives, it can become less accurate.",
        );
        await expect(forecastWarning.getByRole("link")).toHaveCount(
            expectLink ? 1 : 0,
        );

        // Retrospective summary
        await openForecast(page, PAST_DATE);
        const retroWarning = page.locator(
            '[data-latest-usable-production="warning"]',
        );
        await expect(retroWarning).toBeVisible();
        await expect(retroWarning).toContainText(
            "Latest usable production: 3 Dec 2026",
        );
        await expect(retroWarning).toContainText(
            "The forecast is corrected with production up to that day. Until newer data arrives, it can become less accurate.",
        );
        await expect(retroWarning.getByRole("link")).toHaveCount(
            expectLink ? 1 : 0,
        );
    }
});

test("switching displayed version and retrospective answer updates the shown localized date", async ({
    page,
}) => {
    await setupApp(page, { language: "en" });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) => {
            const url = new URL(route.request().url());
            if (url.searchParams.get("date") === PAST_DATE) {
                return route.fulfill({
                    json: retrospectiveWithLatestProduction("2026-12-03"),
                });
            }
            return route.fulfill({
                json: forecastWithLatestProduction(
                    "2026-12-19",
                    "ac_generation",
                    {
                        forecastUpdate: {
                            state: "updated",
                            updated_at: "2026-12-21T07:30:00Z",
                        },
                    },
                ),
            });
        },
    );

    await openForecast(page, FORECAST_DATE);
    await expect(
        page.locator('[data-latest-usable-production="current"]'),
    ).toHaveCount(0);
    await expect(
        page.locator('[data-latest-usable-production="warning"]'),
    ).toHaveCount(0);

    await openForecast(page, PAST_DATE);
    const retroWarning = page.locator(
        '[data-latest-usable-production="warning"]',
    );
    await expect(retroWarning).toBeVisible();
    await expect(retroWarning).toContainText(
        "Latest usable production: 3 Dec 2026",
    );
});

for (const [label, targetDate, payload] of [
    ["forecast", FORECAST_DATE, forecastWithLatestProduction("2026-12-01")],
    [
        "retrospective",
        PAST_DATE,
        retrospectiveWithLatestProduction("2026-12-03"),
    ],
] as const) {
    test(`following the ${label} warning link with a delayed import chunk brings the import control into view and focus`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 360 });
        await setupApp(page, {
            role: "admin",
            language: "en",
            measurementBasis: "ac_generation",
            marketCode: null,
        });
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) => route.fulfill({ json: payload }),
        );
        await openForecast(page, targetDate);

        const held = await holdScriptChunk(page, (body) =>
            body.includes('("ProductionImport")'),
        );
        const warning = page.locator(
            '[data-latest-usable-production="warning"]',
        );
        const link = warning.getByRole("link", {
            name: "Upload production file",
        });
        await expect(link).toBeVisible();
        await link.click();

        await held.reached;
        held.release();
        await expect(page).toHaveURL(
            new RegExp(
                `/app/w/1/plants/${region.id}/production/#production-import$`,
            ),
        );

        const importButton = page
            .locator("#production-import")
            .getByRole("button", { name: "Upload production file" });
        await expect(importButton).toBeVisible();
        await expect(importButton).toBeInViewport();
        await expect(importButton).toBeFocused();
    });
}

test("missing or malformed latest usable production day omits both line and notice", async ({
    page,
}) => {
    await setupApp(page, { language: "en" });
    const latestByDate: Record<string, string | null> = {
        "2026-12-22": null,
        "2026-12-23": "not-a-date",
        "2026-12-24": "2026-02-30",
    };
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) => {
            const url = new URL(route.request().url());
            const date = url.searchParams.get("date") ?? FORECAST_DATE;
            return route.fulfill({
                json: forecastWithLatestProduction(
                    latestByDate[date] ?? null,
                    "ac_generation",
                    { date },
                ),
            });
        },
    );
    await openForecast(page, "2026-12-22");
    for (const date of ["2026-12-22", "2026-12-23", "2026-12-24"]) {
        if (date !== "2026-12-22") {
            await page.getByLabel("Day", { exact: true }).fill(date);
            await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
                date,
            );
        }
        await expect(
            page.locator('[data-latest-usable-production="current"]'),
        ).toHaveCount(0);
        await expect(
            page.locator('[data-latest-usable-production="warning"]'),
        ).toHaveCount(0);
    }
});

test("saved offline forecast omits recent line and renders stale warning with exact localized dates in EN and TR", async () => {
    const enFresh = await savedForecastHtml("en", "2026-12-19");
    expect(enFresh).not.toContain("Latest usable production:");
    expect(enFresh).not.toContain(
        "The forecast is corrected with production up to that day. Until newer data arrives, it can become less accurate.",
    );

    const enStale = await savedForecastHtml("en", "2026-12-01");
    expect(enStale).toContain("Latest usable production: December 1, 2026");
    expect(enStale).toContain(
        "The forecast is corrected with production up to that day. Until newer data arrives, it can become less accurate.",
    );

    const trStale = await savedForecastHtml("tr", "2026-12-01");
    expect(trStale).toContain("Son kullanılabilir üretim: 1 Aralık 2026");
    expect(trStale).toContain(
        "Tahmin o tarihe kadarki üretimle düzeltiliyor. Yeni üretim verisi gelene kadar doğruluğu azalabilir.",
    );

    const missing = await savedForecastHtml("en", null);
    expect(missing).not.toContain("Latest usable production:");
});

const provisionalText = {
    en: "Provisional forecast, based on 9 days of the plant's production.",
    tr: "Geçici tahmin: santralin 9 günlük üretimiyle hesaplandı.",
} as const;
const emailLater = {
    en: "The forecast email starts with 14 days of production.",
    tr: "Tahmin e-postası 14 günlük üretimle başlar.",
} as const;

for (const language of ["en", "tr"] as const) {
    test(`tomorrow's updated provisional forecast explains the mail threshold and requests more data in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await setupApp(page, { language });
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) => {
                return route.fulfill({
                    json: forecastWithLatestProduction(
                        "2026-12-19",
                        "ac_generation",
                        {
                            provisionalRecordDays: 9,
                            productionByUpload: true,
                            forecastUpdate: {
                                state: "updated",
                                updated_at: "2026-12-21T07:30:00Z",
                            },
                        },
                    ),
                });
            },
        );
        await openForecast(page);
        const notice = page.locator("[data-provisional-forecast] .notice");
        await expect(page.locator(".day-totals")).toBeVisible();
        await expect(notice).toContainText(
            `${provisionalText[language]} ${emailLater[language]}`,
        );
        await expect(notice.getByRole("link")).toHaveAttribute(
            "href",
            /\/production\/#production-import$/,
        );
        await expect(notice).not.toHaveClass(/warning/);
        const chart = await page.locator(".chart").boundingBox();
        const line = await notice.boundingBox();
        expect(line!.y + line!.height).toBeLessThanOrEqual(chart!.y);
        expect(
            await page.evaluate(
                () =>
                    document.documentElement.scrollWidth -
                    document.documentElement.clientWidth,
            ),
        ).toBeLessThanOrEqual(0);
    });

    test(`a saved day keeps its provisional line in ${language}`, async () => {
        const provisional = await savedForecastHtml(language, null, 9);
        expect(provisional).toContain(
            `${provisionalText[language]} ${emailLater[language]}`,
        );

        const settled = await savedForecastHtml(language, null);
        expect(settled).not.toMatch(/Provisional forecast|Geçici tahmin/);
    });
}

for (const { days, byUpload, saving, asked, role, language } of [
    { days: 9, byUpload: true, asked: true, role: "admin", language: "tr" },
    { days: 13, byUpload: true, asked: true, role: "admin", language: "en" },
    { days: 9, byUpload: false, asked: false, role: "admin", language: "tr" },
    { days: 13, byUpload: false, asked: false, role: "admin", language: "en" },
    { days: 9, byUpload: true, asked: false, role: "viewer", language: "en" },
    {
        days: 9,
        byUpload: true,
        saving: true,
        asked: false,
        role: "admin",
        language: "tr",
    },
] satisfies {
    days: number;
    byUpload: boolean;
    saving?: boolean;
    asked: boolean;
    role: "admin" | "viewer";
    language: "en" | "tr";
}[]) {
    test(`a forecast on ${days} days ${asked ? "asks for a longer file" : "asks for nothing"} (${saving ? "file being saved" : byUpload ? "files" : "meter"}, ${role}, ${language})`, async ({
        page,
    }) => {
        await setupApp(page, { language, role });
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) =>
                route.fulfill({
                    json: forecastWithLatestProduction(
                        "2026-12-19",
                        "ac_generation",
                        {
                            provisionalRecordDays: days,
                            productionByUpload: byUpload,
                            hasConfirmedFile: saving,
                        },
                    ),
                }),
        );
        await openForecast(page);
        const notice = page.locator("[data-provisional-forecast] .notice");
        await expect(notice).toContainText(
            language === "tr" ? `${days} günlük` : `${days} days`,
        );
        const upload = notice.getByRole("link", {
            name:
                language === "tr"
                    ? "Üretim dosyası yükle"
                    : "Upload production file",
        });
        const longer =
            language === "tr"
                ? "En az son üç haftanın üretim dosyasını yükleyin."
                : "Upload a production file of at least the last three weeks.";
        if (asked) {
            await expect(notice).toContainText(longer);
            await expect(upload).toHaveAttribute(
                "href",
                /\/production\/#production-import$/,
            );
        } else {
            await expect(notice).not.toContainText(longer);
            await expect(upload).toHaveCount(0);
        }
    });
}

for (const language of ["tr", "en"] as const) {
    test(`recorded stop and pending estimate stay visible in ${language}`, async ({
        page,
    }) => {
        await setupApp(page, { language });
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) =>
                route.fulfill({
                    json: {
                        ...retrospectiveWithLatestProduction(null),
                        forecast_update: {
                            state: "updating",
                            updated_at: null,
                            late: false,
                        },
                        day_outages: [
                            {
                                effect: "plant_stopped",
                                starts_at: `${PAST_DATE}T08:00:00Z`,
                                ends_at: `${PAST_DATE}T09:00:00Z`,
                                stations_out: [],
                                available_dc_mw: null,
                            },
                        ],
                    },
                }),
        );
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await openForecast(page, PAST_DATE);
            await expect(
                page.getByText(
                    language === "tr" ? "Güncelleniyor" : "Updating",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(
                page.getByText(
                    language === "tr" ? /Santralin tamamı/ : /Full plant/,
                ),
            ).toBeVisible();
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
        }
    });
}
