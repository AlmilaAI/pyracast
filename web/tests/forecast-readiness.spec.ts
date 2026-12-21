import { accessibilityViolations } from "./support/accessibility";
import { test, expect, type Page } from "./support/test";
import {
    accountWith,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const forecast = "/app/w/1/plants/11/forecast/";
const production = (remedy: string, after_approval = false) => ({
    code: "no_production_data",
    remedy,
    after_approval,
    actor: remedy === "market_code_held" ? "platform_admin" : "workspace_admin",
});
const heldNotice = (tr: boolean) =>
    tr
        ? "Pyracast piyasa (EIC) kodu bağlantısını durdurdu. Yeniden bağlamak için Pyracast'e yazın."
        : "Pyracast stopped the market (EIC) code connection. Write to Pyracast to connect it again.";
const review = { code: "in_review", actor: "platform_admin" };
const progress = {
    basis: "measured",
    meter_days: 25,
    required_meter_days: 7,
};
const meterHours = {
    ...progress,
    meter_days: 7,
};
const meterDays = {
    ...progress,
    meter_days: 6,
};
async function workspace(
    page: Page,
    language: string,
    pending: boolean,
    role: "admin" | "viewer" = "admin",
) {
    const account = await mockApi(page);
    await page.clock.setFixedTime(new Date("2026-12-14T12:00:00Z"));
    account.current = accountWith({ language_preference: language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    let reasons: { code: string; remedy?: string; [fact: string]: unknown }[] =
        [];
    function record() {
        const row = plant.capacity.rows[0]!;
        const other = reasons.some((r) => r.code === "unsupported_mounting");
        const unlicensed = reasons.some((r) => r.remedy === "production_file");
        const regime = {
            rows: [
                {
                    state: "current",
                    licence_kind: unlicensed ? "unlicensed" : "licensed",
                    seller: unlicensed ? "incumbent_supplier" : "self",
                    feeds_consumer_at_connection_point: false,
                    field_sources: {},
                },
            ],
        };
        const capacity = other
            ? {
                  ...plant.capacity,
                  rows: [
                      {
                          ...row,
                          export_limit_mw: null,
                          arrays: [
                              {
                                  ...row.arrays[0],
                                  mount: "other",
                                  other_description: "Solar facade",
                              },
                          ],
                      },
                  ],
              }
            : plant.capacity;
        return {
            ...plant,
            regime,
            capacity,
            current_configuration: pending ? null : plant.current_configuration,
            parameters: { ...plant.parameters, forecast_reasons: reasons },
        };
    }
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    status: pending ? "pending" : "approved",
                    plant: record(),
                    reminder: null,
                },
            ]),
        }),
    );
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: new URL(route.request().url()).searchParams.get("date"),
                timezone: region.timezone,
                freshness: "missing",
                result: null,
                retrospective: null,
                configuration_id: 31,
                unavailable_reason: "forecast_unavailable",
                forecast_reasons: reasons,
            },
        }),
    );
    return async (next: typeof reasons, text: string) => {
        reasons = next;
        await page.goto(forecast);
        await expect(page.getByText(text, { exact: true })).toBeVisible();
        await expect(page.locator("main")).not.toContainText(
            /analog|open.meteo|open.blend|level [0-9]/i,
        );
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= innerWidth,
            ),
        ).toBe(true);
    };
}

for (const language of ["en", "tr"] as const)
    for (const width of [390, 1280]) {
        const tr = language === "tr";
        test(`pending prerequisites in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const show = await workspace(page, language, true);
            await show(
                [review],
                tr
                    ? "Onaydan sonra tahminler yeterli üretim ve hava geçmişi toplanana kadar bekler."
                    : "After approval, forecasts wait for enough production and weather history.",
            );
            expect(await accessibilityViolations(page, "main")).toEqual([]);
            await show(
                [
                    {
                        code: "no_production_data",
                        remedy: "market_code",
                        actor: "workspace_admin",
                    },
                    review,
                ],
                tr
                    ? "Henüz üretim verisi yok. Ayarlar → Teknik bilgiler bölümünden piyasa (EIC) kodunu ekleyin."
                    : "No production data yet. Add the market (EIC) code in Settings → Technical details.",
            );
            const notices = page.locator(".pending-plant-summary .notice");
            await expect(notices.getByRole("button")).toHaveText(
                tr ? "Ekle" : "Add",
            );
            for (const [remedy, en, turkish] of [
                [
                    "market_code_connect",
                    "Market (EIC) code found. Confirm it in Settings → Technical details.",
                    "Piyasa (EIC) kodu bulundu. Ayarlar → Teknik bilgiler bölümünden onaylayın.",
                ],
                [
                    "market_code_correct",
                    "No registered plant was found for the entered market (EIC) code. Check it in Settings → Technical details.",
                    "Girilen piyasa (EIC) koduyla kayıtlı santral bulunamadı. Ayarlar → Teknik bilgiler bölümünden kontrol edin.",
                ],
                [
                    "market_code_review",
                    "Pyracast is reviewing the market (EIC) code.",
                    "Pyracast piyasa (EIC) kodunu inceliyor.",
                ],
                ["market_code_held", heldNotice(false), heldNotice(true)],
                [
                    "market_code_checking",
                    "Checking the market (EIC) code.",
                    "Piyasa (EIC) kodu kontrol ediliyor.",
                ],
                [
                    "production_file",
                    "No production data yet. After approval, upload a production file on the Production screen.",
                    "Henüz üretim verisi yok. Onaydan sonra Üretim ekranından üretim dosyası yükleyin.",
                ],
            ] as const) {
                await show(
                    [review, production(remedy, remedy === "production_file")],
                    tr ? turkish : en,
                );
                await expect(notices.getByRole("button")).toHaveCount(
                    ["market_code_connect", "market_code_correct"].includes(
                        remedy,
                    )
                        ? 1
                        : 0,
                );
                if (
                    remedy === "market_code_connect" ||
                    remedy === "market_code_correct"
                ) {
                    const action =
                        remedy === "market_code_connect"
                            ? tr
                                ? "Onayla"
                                : "Confirm"
                            : tr
                              ? "Değiştir"
                              : "Change";
                    await expect(notices.getByRole("button")).toHaveText(
                        action,
                    );
                    await expect(
                        notices.getByRole("button"),
                    ).toHaveAccessibleName(
                        action +
                            (tr
                                ? ": Piyasa (EIC) kodu"
                                : ": Market (EIC) code"),
                    );
                }
                if (remedy === "market_code_held")
                    await expect(
                        notices.getByRole("link", {
                            name: "info@pyracast.app",
                        }),
                    ).toHaveAttribute("href", "mailto:info@pyracast.app");
                await expect(
                    page.locator(".pending-plant-summary .review-footer"),
                ).toHaveCount(0);
            }
            const day = { first_day: "2026-01-01" };
            await show(
                [
                    {
                        ...day,
                        code: "export_limit_not_known",
                        missing_field: "licence_power",
                    },
                    production("market_code"),
                    review,
                    {
                        ...day,
                        code: "unsupported_mounting",
                        mount_kind: "other",
                    },
                ],
                tr
                    ? "Henüz üretim verisi yok. Ayarlar → Teknik bilgiler bölümünden piyasa (EIC) kodunu ekleyin."
                    : "No production data yet. Add the market (EIC) code in Settings → Technical details.",
            );
            await expect(
                notices.getByText(
                    tr
                        ? /^1 Ocak 2026 tarihinden itibaren:/
                        : /^From 1 January 2026:/,
                ),
            ).toHaveCount(2);
            await expect(notices.getByRole("button")).toHaveCount(2);
            expect(await accessibilityViolations(page, "main")).toEqual([]);
        });
        test(`forecast omits preliminary figures in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const show = await workspace(page, language, false);
            const plain = tr
                ? "İlk tahmin için geçmiş veriler toplanıyor."
                : "Gathering history before the first forecast.";
            const history = { code: "gathering_history", actor: "none" };
            for (const counts of [null, progress, meterHours, meterDays]) {
                const preliminary = counts && {
                    ...counts,
                    basis: "preliminary",
                };
                await show([{ ...history, progress: preliminary }], plain);
                await expect(
                    page.locator("section.panel .section-heading p:not(.fine)"),
                ).not.toContainText(/\d/);
            }
        });
        test(`viewers see who can reconnect a stopped code in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const show = await workspace(page, language, false, "viewer");
            await show(
                [production("market_code_connect")],
                tr
                    ? "Piyasa (EIC) kodu bulundu. Çalışma alanı yöneticisinin kodu onaylaması gerekiyor."
                    : "Market (EIC) code found. The workspace administrator needs to confirm it.",
            );
            await show(
                [production("market_code_held")],
                tr
                    ? "Pyracast piyasa (EIC) kodu bağlantısını durdurdu. Çalışma alanı yöneticisinin yeniden bağlamak için Pyracast'e yazması gerekiyor."
                    : "Pyracast stopped the market (EIC) code connection. The workspace administrator needs to write to Pyracast to connect it again.",
            );
        });
        test(`forecast reports dated history in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const show = await workspace(page, language, false);
            const history = {
                code: "gathering_history",
                actor: "none",
                progress,
            };
            await show(
                [history],
                tr
                    ? "İlk tahmin için geçmiş veriler toplanıyor: 7/7 gün."
                    : "Gathering history for the first forecast: 7 of 7 days.",
            );
            expect(await accessibilityViolations(page, "main")).toEqual([]);
            await show(
                [{ ...history, progress: meterHours }],
                tr
                    ? "İlk tahmin için geçmiş veriler toplanıyor: 7/7 gün."
                    : "Gathering history for the first forecast: 7 of 7 days.",
            );
            await show(
                [{ ...history, progress: meterDays }],
                tr
                    ? "İlk tahmin için geçmiş veriler toplanıyor: 6/7 gün."
                    : "Gathering history for the first forecast: 6 of 7 days.",
            );
            await show(
                [
                    production("production_file"),
                    { code: "waiting_for_weather_data" },
                ],
                tr
                    ? "Henüz üretim verisi yok. Üretim ekranından üretim dosyası yükleyin."
                    : "No production data yet. Upload a production file on the Production screen.",
            );
            await expect(
                page.getByText(
                    tr
                        ? "Santralin konumu için hava verileri bekleniyor."
                        : "Waiting for weather data at the plant's location.",
                ),
            ).toBeVisible();
            await show([production("market_code_held")], heldNotice(tr));
            await expect(
                page
                    .locator("section.panel")
                    .getByRole("link", { name: "info@pyracast.app" }),
            ).toHaveAttribute("href", "mailto:info@pyracast.app");
            await show(
                [production("market_code_connecting")],
                tr
                    ? "Piyasa (EIC) kodu bağlanıyor."
                    : "Connecting the market (EIC) code.",
            );
            await show(
                [production("awaiting_market_readings")],
                tr
                    ? "Bağlı piyasa sayacından üretim verileri bekleniyor."
                    : "Waiting for production readings from the connected market meter.",
            );
            await show(
                [{ code: "downloading_weather_history" }],
                tr
                    ? "Santralin konumu için geçmiş hava verileri indiriliyor."
                    : "Downloading weather history for the plant's location.",
            );
            await show(
                [{ code: "export_limit_zero", first_day: "2025-10-01" }],
                tr
                    ? "1 Ekim 2025 tarihinden itibaren: Şebekeye veriş sınırı sıfırken henüz tahmin yapılmıyor."
                    : "From 1 October 2025: Forecasts are not yet available when the grid export limit is zero.",
            );
            await show(
                [],
                tr ? "Bu gün için tahmin yok." : "No forecast for this day.",
            );
        });
    }

test("viewers see who can supply the missing production data", async ({
    page,
}) => {
    const show = await workspace(page, "en", true, "viewer");
    await show(
        [production("market_code"), review],
        "No production data yet. The workspace administrator needs to add the market (EIC) code.",
    );
    await expect(page.locator(".pending-plant-summary button")).toHaveCount(0);
    const forecastForViewer = await workspace(page, "en", false, "viewer");
    await forecastForViewer(
        [production("production_file")],
        "No production data yet. The workspace administrator needs to upload a production file on the Production screen.",
    );
});

for (const language of ["en", "tr"])
    for (const width of [390, 1280])
        test(`pending prerequisites wait for the plant record and never guess on failure in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            await workspace(page, language, true);
            let release!: () => void;
            const held = new Promise<void>((resolve) => {
                release = resolve;
            });
            await page.route("**/api/tenants/1/sites/", async (route) => {
                await held;
                await route.fulfill({ status: 500, json: {} });
            });
            const requested = page.waitForRequest("**/api/tenants/1/sites/");
            await page.goto(forecast);
            await requested;
            await expect(page.locator(".pending-plant-summary")).toHaveCount(0);
            release();
            await expect(
                page.getByRole("button", {
                    name: language === "tr" ? "Tekrar dene" : "Try again",
                }),
            ).toBeVisible();
            await expect(page.locator(".pending-plant-summary")).toHaveCount(0);
        });

test("forecast tab renders measured progress, either-source, connecting and unsupported-mounting notices together", async ({
    page,
}) => {
    await workspace(page, "en", false);
    await page.route("**/plants/21/forecast/**", (route) => {
        const date = new URL(route.request().url()).searchParams.get("date");
        return route.fulfill({
            json: {
                date,
                timezone: region.timezone,
                freshness: "missing",
                result: null,
                retrospective: null,
                configuration_id: 31,
                unavailable_reason: "forecast_unavailable",
                forecast_reasons:
                    date === "2026-12-14"
                        ? [production("market_code_connecting")]
                        : [
                              {
                                  code: "gathering_history",
                                  actor: "none",
                                  progress: meterDays,
                              },
                              production("production_file_or_market_code"),
                              {
                                  code: "unsupported_mounting",
                                  mount_kind: "other",
                                  actor: "platform_admin",
                              },
                          ],
            },
        });
    });

    await page.goto(`${forecast}?date=2026-12-15`);
    const panel = page.locator("section.panel");
    await expect(
        panel.getByText(
            "Gathering history for the first forecast: 6 of 7 days.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        panel.getByText(
            "No production data yet. Add the market (EIC) code in Settings → Technical details, or upload a production file on the Production screen.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        panel.getByText(
            "Forecasts are not yet available for this panel mounting.",
            { exact: true },
        ),
    ).toBeVisible();

    await page.getByLabel("Forecast date").fill("2026-12-14");
    await expect(
        panel.getByText("Connecting the market (EIC) code.", { exact: true }),
    ).toBeVisible();
});
