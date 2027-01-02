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
    actor:
        remedy === "market_code_held"
            ? "platform_admin"
            : remedy === "production_file_received"
              ? "none"
              : "workspace_admin",
});
const heldNotice = (tr: boolean) =>
    tr
        ? "Pyracast EIC kodu bağlantısını durdurdu. Yeniden bağlamak için Pyracast'e yazın."
        : "Pyracast stopped the EIC code connection. Write to Pyracast to connect it again.";
const fileLength = (tr: boolean) =>
    tr
        ? "İlk tahmin için dosyada en az son 7 günün saatlik üretimi olsun (önerimiz 3 hafta). Üç ay ve daha uzun bir dosya geçmiş günlerinizi Karşılaştırma'da da gösterir."
        : "For a first forecast, include at least the last 7 days of hourly production (ideally 3 weeks). A file of three months or longer also shows your past days in Comparison.";
const waitsForMeter = (tr: boolean) =>
    tr
        ? "İlk tahmin için piyasa sayacından en az 7 günlük üretim gerekir; geçmiş günler de sayılır."
        : "The first forecast needs at least 7 days of market meter readings; past days count too.";
const upload = (tr: boolean) =>
    tr ? "Üretim dosyası yükle" : "Upload production file";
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
    await page.route("**/regions/*/reminders/", (route) =>
        route.fulfill({ json: { first_email_to: "creator" } }),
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
                    ? "İlk tahmin için piyasa sayacından en az 7 günlük üretim gerekir; geçmiş günler de sayılır."
                    : "The first forecast needs at least 7 days of market meter readings; past days count too.",
            );
            await expect(
                page.locator(".pending-plant-summary > p").first(),
            ).toHaveText(
                tr
                    ? "Pyracast bilgilerinizi inceliyor; sonucu e-postayla bildireceğiz. Santral onaylanınca tahmin e-postası, santrali ekleyen kişiye gitmeye başlar."
                    : "Pyracast is reviewing your details; we will email you the result. Once the plant is approved, the forecast email starts going to the person who added it.",
            );
            await expect(
                page.getByText(
                    tr
                        ? "Onaydan sonra Pyracast bu santralin üretimini piyasa sayacından kendisi okur."
                        : "After approval, Pyracast reads this plant's production from the market meter automatically.",
                    { exact: true },
                ),
            ).toBeVisible();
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
                    ? "Henüz üretim verisi yok. EIC kodunu ekleyin."
                    : "No production data yet. Add the EIC code.",
            );
            const notices = page.locator(".pending-plant-summary .notice");
            await expect(notices.getByRole("button")).toHaveText(
                tr ? "Ekle" : "Add",
            );
            for (const [remedy, en, turkish] of [
                [
                    "market_code_connect",
                    "EIC code found. Confirm it.",
                    "EIC kodu bulundu. Onaylayın.",
                ],
                [
                    "market_code_correct",
                    "No registered plant was found for the entered EIC code. Check it.",
                    "Girilen EIC koduyla kayıtlı santral bulunamadı. Kontrol edin.",
                ],
                [
                    "market_code_review",
                    "Pyracast is reviewing the EIC code.",
                    "Pyracast EIC kodunu inceliyor.",
                ],
                ["market_code_held", heldNotice(false), heldNotice(true)],
                [
                    "market_code_checking",
                    "Checking the EIC code.",
                    "EIC kodu kontrol ediliyor.",
                ],
                [
                    "production_file",
                    "No production data yet. You can upload your production file while the plant is under review.",
                    "Henüz üretim verisi yok. İnceleme sürerken üretim dosyanızı yükleyebilirsiniz.",
                ],
                [
                    "production_file_received",
                    "We have your production file; it is saved once the plant is approved.",
                    "Üretim dosyanız alındı; santral onaylanınca kaydedilecek.",
                ],
            ] as const) {
                await show([review, production(remedy)], tr ? turkish : en);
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
                        action + (tr ? ": EIC kodu" : ": EIC code"),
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
                await expect(
                    notices.getByText(fileLength(tr), { exact: true }),
                ).toHaveCount(remedy === "production_file" ? 1 : 0);
                await expect(
                    notices.getByRole("link", { name: upload(tr) }),
                ).toHaveCount(remedy === "production_file" ? 1 : 0);
            }
            expect(await accessibilityViolations(page, "main")).toEqual([]);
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
                    ? "Henüz üretim verisi yok. EIC kodunu ekleyin."
                    : "No production data yet. Add the EIC code.",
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
            await show(
                [
                    production("production_file"),
                    review,
                    {
                        ...day,
                        code: "unsupported_mounting",
                        mount_kind: "other",
                    },
                ],
                tr
                    ? "Henüz üretim verisi yok. İnceleme sürerken üretim dosyanızı yükleyebilirsiniz."
                    : "No production data yet. You can upload your production file while the plant is under review.",
            );
            await expect(page.getByText(fileLength(tr))).toHaveCount(0);
        });
        test(`forecast counts the days of the last check, never a zero, in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const show = await workspace(page, language, false);
            const plain = tr
                ? "7 günlük üretim verisi gelince tahmin hazırlanır."
                : "Forecasting starts once 7 days of output are available.";
            const history = { code: "gathering_history", actor: "none" };
            const preliminary = (meter_days: number) => ({
                ...progress,
                basis: "preliminary",
                meter_days,
            });
            await show(
                [{ ...history, progress: preliminary(3) }],
                tr
                    ? "İlk tahmin için geçmiş veriler toplanıyor: 3/7 gün."
                    : "Gathering history for the first forecast: 3 of 7 days.",
            );
            for (const counts of [null, preliminary(0)]) {
                await show([{ ...history, progress: counts }], plain);
                await expect(
                    page.locator(
                        "section.panel .forecast-heading p:not(.fine)",
                    ),
                ).not.toContainText(/\b0\b/);
            }
        });
        test(`a file of three days asks for a longer one in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const counted = tr
                ? "Tahmin için 7 günlük üretim gerekiyor, şu an 3 gün var."
                : "Production so far: 3 of the 7 days a forecast needs.";
            const longer = tr
                ? "En az son 14 günün saatlik üretimini yükleyin (önerimiz 3 hafta)."
                : "Upload hourly production for at least the last 14 days (ideally 3 weeks).";
            const short = {
                code: "gathering_history",
                actor: "workspace_admin",
                remedy: "production_file",
                progress: { ...progress, meter_days: 3 },
            };
            const link = page
                .locator("section.panel")
                .getByRole("link", { name: upload(tr) });

            const show = await workspace(page, language, false);
            await show([short], `${counted} ${longer}`);
            await expect(link).toHaveAttribute(
                "href",
                "/app/w/1/plants/11/production/#production-import",
            );
            await expect(page.getByText(waitsForMeter(tr))).toHaveCount(0);
            expect(await accessibilityViolations(page, "main")).toEqual([]);

            await show(
                [{ ...short, actor: "none", remedy: undefined }],
                tr
                    ? "İlk tahmin için geçmiş veriler toplanıyor: 3/7 gün."
                    : "Gathering history for the first forecast: 3 of 7 days.",
            );
            await expect(link).toHaveCount(0);

            const showViewer = await workspace(page, language, false, "viewer");
            await showViewer(
                [short],
                `${counted} ${
                    tr
                        ? "Çalışma alanı yöneticisinin en az son 14 günün saatlik üretimini yüklemesi gerekiyor (önerimiz 3 hafta)."
                        : "The workspace administrator needs to upload hourly production for at least the last 14 days (ideally 3 weeks)."
                }`,
            );
            await expect(link).toHaveCount(0);
        });
        test(`a plant on files reads nothing about the market meter in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const show = await workspace(page, language, false);
            await show(
                [production("production_file")],
                tr ? "Henüz üretim verisi yok." : "No production data yet.",
            );
            await expect(page.getByText(fileLength(tr))).toBeVisible();
            await expect(page.getByText(waitsForMeter(tr))).toHaveCount(0);
        });
        test(`viewers see who can reconnect a stopped code in ${language} at ${width}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const show = await workspace(page, language, false, "viewer");
            await show(
                [production("market_code_connect")],
                tr
                    ? "EIC kodu bulundu. Çalışma alanı yöneticisinin kodu onaylaması gerekiyor."
                    : "EIC code found. The workspace administrator needs to confirm it.",
            );
            await show(
                [production("market_code_held")],
                tr
                    ? "Pyracast EIC kodu bağlantısını durdurdu. Çalışma alanı yöneticisinin yeniden bağlamak için Pyracast'e yazması gerekiyor."
                    : "Pyracast stopped the EIC code connection. The workspace administrator needs to write to Pyracast to connect it again.",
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
                tr ? "Henüz üretim verisi yok." : "No production data yet.",
            );
            await expect(
                page.getByText(
                    tr
                        ? "Santralinizin tahmini hazırlanıyor."
                        : "Your plant's forecast is being prepared.",
                ),
            ).toHaveCount(0);
            await expect(
                page.getByRole("link", {
                    name: tr
                        ? "Üretim dosyası yükle"
                        : "Upload production file",
                }),
            ).toHaveAttribute(
                "href",
                "/app/w/1/plants/11/production/#production-import",
            );
            const lines = page.locator("section.panel .forecast-heading p");
            await expect(
                lines.filter({ hasText: fileLength(tr) }),
            ).toBeVisible();
            const texts = await lines.allTextContents();
            expect(texts.indexOf(fileLength(tr))).toBe(
                texts.findIndex((text) =>
                    text.startsWith(
                        tr
                            ? "Henüz üretim verisi yok."
                            : "No production data yet.",
                    ),
                ) + 1,
            );
            expect(await accessibilityViolations(page, "main")).toEqual([]);
            const codePage =
                "/app/w/1/plants/11/settings/?view=configuration#plant-code";
            for (const [remedy, link] of [
                ["market_code", tr ? "EIC kodunu ekle" : "Add EIC code"],
                [
                    "market_code_connect",
                    tr ? "EIC kodunu onayla" : "Confirm EIC code",
                ],
                [
                    "market_code_correct",
                    tr ? "EIC kodunu kontrol et" : "Check EIC code",
                ],
            ] as const) {
                await show([production(remedy)], waitsForMeter(tr));
                await expect(
                    page.getByRole("link", { name: link }),
                ).toHaveAttribute("href", codePage);
            }
            await show([production("market_code_held")], heldNotice(tr));
            await expect(
                page
                    .locator("section.panel")
                    .getByRole("link", { name: "info@pyracast.app" }),
            ).toHaveAttribute("href", "mailto:info@pyracast.app");
            await show(
                [production("market_code_connecting")],
                tr ? "EIC kodu bağlanıyor." : "Connecting the EIC code.",
            );
            await show(
                [production("awaiting_market_readings")],
                tr
                    ? "Bağlı piyasa sayacından üretim verileri bekleniyor."
                    : "Waiting for production readings from the connected market meter.",
            );
            await show(
                [{ code: "export_limit_zero", first_day: "2025-10-01" }],
                tr
                    ? "1 Ekim 2025 tarihinden itibaren: Şebekeye veriş sınırı sıfır olan santraller için tahmin yapılmıyor."
                    : "From 1 October 2025: No forecast is made for plants with a grid export limit of zero.",
            );
            await show(
                [],
                tr ? "Bu gün için tahmin yok." : "No forecast for this day.",
            );
        });
    }

test("a plant back in review is not offered an upload", async ({ page }) => {
    const show = await workspace(page, "en", false);
    await show(
        [production("production_file", true), review],
        "No production data yet. After approval, upload a production file on the Production screen.",
    );
    await expect(page.getByRole("link", { name: upload(false) })).toHaveCount(
        0,
    );
    await show(
        [production("production_file_received", true), review],
        "We have your production file; it is saved once the plant is approved.",
    );
});

test("a file that is being saved asks nobody", async ({ page }) => {
    const show = await workspace(page, "en", false);
    await show(
        [production("production_file_received")],
        "We have your production file; it is being saved.",
    );
    await expect(page.getByRole("link", { name: upload(false) })).toHaveCount(
        0,
    );
});

for (const language of ["en", "tr"])
    test(`a new plant hands over its file on a phone in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        await page.setViewportSize({ width: 390, height: 844 });
        const show = await workspace(page, language, true);
        let active: Record<string, unknown> | null = null;
        let latest: Record<string, unknown> | null = null;
        await page.route("**/production/imports/", (route) => {
            if (route.request().method() === "GET")
                return route.fulfill({ json: { active, latest } });
            active = {
                id: 7,
                status: "review",
                stop_reason: "",
                review_version: 1,
                file_name: "2026.xlsx",
                timezone: region.timezone,
                measurement_basis: "ac_generation",
                interval_minutes: 60,
                file_unit: "kWh",
                display_units: plant.display_units,
                has_refused_rows: false,
                finished_at: null,
                progress: { days_done: 0, days_total: 120, written: 0 },
                review: {
                    questions: [],
                    column: "Üretim (kWh)",
                    column_options: [
                        {
                            column: "Üretim (kWh)",
                            fits_capacity: true,
                            inferred_unit: "kWh",
                            unit_choices: [],
                            example_producing_row: {},
                        },
                    ],
                    period: {
                        first_day: "2026-08-01",
                        last_day: "2026-11-28",
                        days: 120,
                    },
                    writable: 2880,
                    warnings: [],
                },
            };
            return route.fulfill({ status: 201, json: active });
        });
        await page.route("**/production/imports/7/confirm/", (route) =>
            route.fulfill({ json: (active = { ...active, status: "queued" }) }),
        );
        await page.route("**/production/imports/7/cancel/", (route) => {
            latest = { ...active, status: "cancelled" };
            active = null;
            return route.fulfill({ json: latest });
        });
        await show(
            [production("production_file"), review],
            tr
                ? "Henüz üretim verisi yok. İnceleme sürerken üretim dosyanızı yükleyebilirsiniz."
                : "No production data yet. You can upload your production file while the plant is under review.",
        );
        await page.getByRole("link", { name: upload(tr) }).click();
        await expect(
            page.getByRole("button", { name: upload(tr) }),
        ).toBeVisible();
        await expect(page.locator("main input[type=date]")).toHaveCount(0);
        await expect(page.locator("main table")).toHaveCount(0);
        await page.locator('input[type="file"]').setInputFiles({
            name: "2026.xlsx",
            mimeType: "application/octet-stream",
            buffer: Buffer.from("PK"),
        });
        await page
            .getByRole("button", {
                name: tr ? "Yüklemeyi onayla" : "Confirm upload",
            })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "Üretim dosyanız alındı; santral onaylanınca kaydedilecek."
                    : "We have your production file; it is saved once the plant is approved.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(page.getByRole("progressbar")).toHaveCount(0);
        expect(await accessibilityViolations(page, "main")).toEqual([]);
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= innerWidth,
            ),
        ).toBe(true);
        await page
            .getByRole("button", { name: tr ? "İptal" : "Cancel", exact: true })
            .click();
        await expect(
            page.getByText(tr ? "Yükleme iptal edildi." : "Upload cancelled."),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: upload(tr) }),
        ).toBeVisible();
    });

test("Production of a plant that needs no file waits for its approval", async ({
    page,
}) => {
    const show = await workspace(page, "en", true);
    await show([review], "Submitted record");
    await page.goto("/app/w/1/plants/11/production/");
    await expect(
        page.getByText(
            "Production data appears here once the plant is approved.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(page.locator("main input[type=date]")).toHaveCount(0);
    await expect(page.locator("main table")).toHaveCount(0);
});

test("viewers see who can supply the missing production data", async ({
    page,
}) => {
    const show = await workspace(page, "en", true, "viewer");
    await show(
        [production("market_code"), review],
        "No production data yet. The workspace administrator needs to add the EIC code.",
    );
    await expect(page.locator(".pending-plant-summary button")).toHaveCount(0);
    await expect(
        page.getByText("Pyracast is reviewing your details. ", {
            exact: false,
        }),
    ).toBeVisible();
    const forecastForViewer = await workspace(page, "en", false, "viewer");
    await forecastForViewer(
        [production("production_file")],
        "No production data yet. The workspace administrator needs to upload a production file on the Production screen.",
    );
    await expect(page.getByText(fileLength(false))).toHaveCount(0);
    await expect(page.getByText("at least 7 days")).toHaveCount(0);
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

for (const language of ["en", "tr"] as const)
    test(`a coming day of a plant whose forecasts are off says since when and how to come back (${language})`, async ({
        page,
    }) => {
        await workspace(page, language, false);
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                json: {
                    date: "2026-12-15",
                    timezone: region.timezone,
                    freshness: "missing",
                    result: null,
                    retrospective: null,
                    configuration_id: 31,
                    unavailable_reason: "forecast_unavailable",
                    forecast_reasons: [],
                    forecasts_off_since: "2026-12-08",
                },
            }),
        );

        await page.goto(`${forecast}?date=2026-12-15`);
        const panel = page.locator("section.panel");
        await expect(
            panel.getByText(
                language === "en"
                    ? "Forecasts have been off since Tuesday 8 December. Your past days, Comparison and files stay open. To turn them on again, write to info@pyracast.app."
                    : "Tahminler 8 Aralık Salı gününden beri kapalı. Geçmiş günleriniz, Karşılaştırma ve dosyalarınız açık. Yeniden açmak için info@pyracast.app adresine yazın.",
            ),
        ).toBeVisible();
        await expect(
            panel.getByRole("link", { name: "info@pyracast.app" }),
        ).toHaveAttribute("href", "mailto:info@pyracast.app");
    });

for (const { state, english, turkish } of [
    {
        state: "trial",
        english: "Trial · last forecast email Monday 7 December",
        turkish: "Deneme · son tahmin e-postası 7 Aralık Pazartesi",
    },
    {
        state: "ends",
        english:
            "The last forecast email comes on Monday 7 December and covers Tuesday 8 December. From then on you need a forecast of your own. Questions: info@pyracast.app",
        turkish:
            "Son tahmin e-postası 7 Aralık Pazartesi günü gelir ve 8 Aralık Salı gününü kapsar. Sonraki günlerin tahminini sizin hazırlamanız gerekir. Sorularınız için: info@pyracast.app",
    },
    {
        state: "goes_on",
        english:
            "The forecast emails will keep coming after Monday 7 December.",
        turkish:
            "Tahmin e-postaları 7 Aralık Pazartesi gününden sonra da gelmeye devam edecek.",
    },
])
    for (const language of ["en", "tr"] as const)
        test(`Forecast says what follows the last forecast email: ${state} (${language})`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            await workspace(page, language, false);
            await page.route("**/plants/21/forecast/**", (route) =>
                route.fulfill({
                    json: {
                        date: "2026-12-04",
                        timezone: region.timezone,
                        freshness: "missing",
                        result: null,
                        retrospective: null,
                        configuration_id: 31,
                        unavailable_reason: "forecast_unavailable",
                        forecast_reasons: [],
                        last_mail: { state, day: "2026-12-07" },
                    },
                }),
            );

            await page.goto(`${forecast}?date=2026-12-04`);

            const line = page.getByText(language === "en" ? english : turkish, {
                exact: true,
            });
            await expect(line).toBeVisible();
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBe(0);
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
        panel.getByText("No production data yet.", { exact: true }),
    ).toBeVisible();
    await expect(
        panel.getByRole("link", { name: "Add EIC code" }),
    ).toBeVisible();
    await expect(
        panel.getByRole("link", { name: "Upload production file" }),
    ).toBeVisible();
    await expect(
        panel.getByText("No forecast is made for this panel mounting.", {
            exact: true,
        }),
    ).toBeVisible();

    await page.getByLabel("Day", { exact: true }).fill("2026-12-14");
    await expect(
        panel.getByText("Connecting the EIC code.", { exact: true }),
    ).toBeVisible();
});

for (const language of ["tr", "en"] as const) {
    test(`unlicensed 3-line metering checklist shows only when file is still needed and user can upload (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const tr = language === "tr";

        let state: {
            licenceKind: "unlicensed" | "licensed";
            measurementBasis: "ac_generation" | "net_export";
            pending: boolean;
            role: "admin" | "viewer";
            reasons: {
                code: string;
                remedy?: string;
                after_approval?: boolean;
                actor?: string;
            }[];
        } = {
            licenceKind: "unlicensed",
            measurementBasis: "ac_generation",
            pending: false,
            role: "admin",
            reasons: [production("production_file")],
        };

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
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: state.role,
                    }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        status: state.pending ? "pending" : "approved",
                        plant: {
                            ...plant,
                            current_configuration: state.pending
                                ? null
                                : {
                                      ...plant.current_configuration,
                                      measurement_basis: state.measurementBasis,
                                  },
                            regime: {
                                revision: 1,
                                rows: [
                                    {
                                        entry: 1,
                                        first_day: "2025-01-01",
                                        state: "current",
                                        licence_kind: state.licenceKind,
                                        seller:
                                            state.licenceKind === "unlicensed"
                                                ? "incumbent_supplier"
                                                : "self",
                                        feeds_consumer_at_connection_point:
                                            state.measurementBasis ===
                                            "ac_generation",
                                        field_sources: {},
                                    },
                                ],
                            },
                            parameters: {
                                ...plant.parameters,
                                measurement_basis: state.measurementBasis,
                                forecast_reasons: state.reasons,
                            },
                        },
                        reminder: null,
                    },
                ]),
            }),
        );
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                json: {
                    date: new URL(route.request().url()).searchParams.get(
                        "date",
                    ),
                    timezone: region.timezone,
                    freshness: "missing",
                    result: null,
                    retrospective: null,
                    configuration_id: 31,
                    unavailable_reason: "forecast_unavailable",
                    forecast_reasons: state.reasons,
                },
            }),
        );
        await page.route("**/api/**/production/**", (route) => {
            if (route.request().url().includes("/imports/"))
                return route.fulfill({ json: { active: null, latest: null } });
            return route.fulfill({
                json: {
                    date: "2026-12-13",
                    timezone: region.timezone,
                    measurement_basis: state.measurementBasis,
                    interval_minutes: 60,
                    display_units: plant.display_units,
                    intervals: [],
                },
            });
        });

        const checklist = page.locator("[data-unlicensed-metering-checklist]");

        // 1a) Approved unlicensed ac_generation plant needing file -> inverter/generation meter & explicit 500 vs 100 upload warning on Forecast AND Production (with period explanation).
        await page.goto(forecast);
        await expect(checklist).toBeVisible();
        await expect(checklist.locator("li")).toHaveCount(3);
        await expect(checklist.locator("li").first()).toContainText(
            tr ? "inverter" : "inverter",
        );
        await expect(checklist.locator("li").nth(2)).toContainText(
            tr
                ? "500 kWh üretimi yükleyin, şebekeye verilen 100 kWh'ı kullanmayın"
                : "upload the 500 kWh generated, not the 100 kWh exported",
        );
        await expect(checklist).not.toContainText(
            /12 ay|12 months|dilekçe|petition/i,
        );
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page, "main")).toEqual([]);

        await page.goto("/app/w/1/plants/11/production/");
        await expect(
            page.getByRole("button", { name: upload(tr) }),
        ).toBeVisible();
        await expect(
            page.getByText(fileLength(tr), { exact: true }),
        ).toBeVisible();
        await expect(checklist).toBeVisible();
        await expect(checklist.locator("li")).toHaveCount(3);
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page, "main")).toEqual([]);

        // 1b) Approved unlicensed net_export plant needing file -> grid export / settlement meter guidance, NOT ac_generation instruction.
        state = {
            licenceKind: "unlicensed",
            measurementBasis: "net_export",
            pending: false,
            role: "admin",
            reasons: [production("production_file")],
        };
        await page.goto(forecast);
        await expect(checklist).toBeVisible();
        await expect(checklist.locator("li")).toHaveCount(3);
        await expect(checklist.locator("li").first()).toContainText(
            tr ? "Şebekeye veriş" : "grid export",
        );
        await expect(checklist.locator("li").nth(2)).not.toContainText(
            tr ? "500 kWh üretimi yükleyin" : "upload the 500 kWh generated",
        );
        expect(await accessibilityViolations(page, "main")).toEqual([]);

        // 2) Pending unlicensed plant needing file before approval -> visible on Pending summary AND Production import.
        state = {
            licenceKind: "unlicensed",
            measurementBasis: "ac_generation",
            pending: true,
            role: "admin",
            reasons: [production("production_file"), review],
        };
        await page.goto(forecast);
        await expect(checklist).toBeVisible();
        await page.goto("/app/w/1/plants/11/production/");
        await expect(
            page.getByText(fileLength(tr), { exact: true }),
        ).toBeVisible();
        await expect(checklist).toBeVisible();

        // 3) Unlicensed plant whose file was ALREADY received -> HIDDEN (sufficientFileRequest is satisfied).
        state = {
            licenceKind: "unlicensed",
            measurementBasis: "ac_generation",
            pending: false,
            role: "admin",
            reasons: [production("production_file_received")],
        };
        await page.goto(forecast);
        await expect(
            page.getByText(
                tr
                    ? "Üretim dosyanız alındı; kaydediliyor."
                    : "We have your production file; it is being saved.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(checklist).toHaveCount(0);
        await page.goto("/app/w/1/plants/11/production/");
        await expect(
            page.getByRole("button", { name: upload(tr) }),
        ).toBeVisible();
        await expect(checklist).toHaveCount(0);

        // 4) Unlicensed plant back in review (after_approval: true) -> HIDDEN.
        state = {
            licenceKind: "unlicensed",
            measurementBasis: "ac_generation",
            pending: false,
            role: "admin",
            reasons: [production("production_file", true), review],
        };
        await page.goto(forecast);
        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. Onaydan sonra Üretim ekranından üretim dosyası yükleyin."
                    : "No production data yet. After approval, upload a production file on the Production screen.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(checklist).toHaveCount(0);

        // 5) Licensed plant asking for file -> HIDDEN.
        state = {
            licenceKind: "licensed",
            measurementBasis: "net_export",
            pending: false,
            role: "admin",
            reasons: [production("production_file")],
        };
        await page.goto(forecast);
        await expect(
            page.getByText(
                tr ? "Henüz üretim verisi yok." : "No production data yet.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(checklist).toHaveCount(0);
        await page.goto("/app/w/1/plants/11/production/");
        await expect(
            page.getByRole("button", { name: upload(tr) }),
        ).toBeVisible();
        await expect(checklist).toHaveCount(0);

        // 6) Read-only viewer on unlicensed plant -> HIDDEN.
        state = {
            licenceKind: "unlicensed",
            measurementBasis: "ac_generation",
            pending: false,
            role: "viewer",
            reasons: [production("production_file")],
        };
        await page.goto(forecast);
        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. Çalışma alanı yöneticisinin Üretim ekranından üretim dosyası yüklemesi gerekiyor."
                    : "No production data yet. The workspace administrator needs to upload a production file on the Production screen.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(checklist).toHaveCount(0);
    });

    test(`pending plant upload link matches first-review eligibility and hides when after_approval or unavailable (${language})`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const account = await mockApi(page);
        await page.clock.setFixedTime(new Date("2026-12-14T12:00:00Z"));
        account.current = accountWith({ language_preference: language });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        let role: "admin" | "viewer" = "admin";
        let readingsUnavailable = false;
        let reasons: Record<string, unknown>[] = [];
        let hasConfig = false;
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({ id: 1, name: "Sunfield Energy", role }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        status: "pending",
                        reminder: null,
                        plant: {
                            ...plant,
                            readings_unavailable: readingsUnavailable,
                            current_configuration: hasConfig
                                ? plant.current_configuration
                                : null,
                            regime: {
                                rows: [
                                    {
                                        state: "current",
                                        licence_kind: "unlicensed",
                                        seller: "incumbent_supplier",
                                        feeds_consumer_at_connection_point: false,
                                        field_sources: {},
                                    },
                                ],
                            },
                            parameters: {
                                ...plant.parameters,
                                measurement_basis: "ac_generation",
                                forecast_reasons: reasons,
                            },
                        },
                    },
                ]),
            }),
        );
        await page.route("**/regions/*/reminders/", (route) =>
            route.fulfill({ json: { first_email_to: "creator" } }),
        );

        const uploadLink = page.getByRole("link", { name: upload(tr) });

        // 1. First-review eligible writer: shows matching copy and upload link.
        reasons = [production("production_file", false), review];
        await page.goto(forecast);
        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. İnceleme sürerken üretim dosyanızı yükleyebilirsiniz."
                    : "No production data yet. You can upload your production file while the plant is under review.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(uploadLink).toBeVisible();

        // 2. after_approval: true on pending plant: honest after-approval wording, NO upload link.
        reasons = [production("production_file", true), review];
        await page.goto(forecast);
        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. Onaydan sonra Üretim ekranından üretim dosyası yükleyin."
                    : "No production data yet. After approval, upload a production file on the Production screen.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(uploadLink).toHaveCount(0);

        // 2b. Re-review (already approved once): NO upload link.
        hasConfig = true;
        reasons = [production("production_file", true), review];
        await page.goto(forecast);
        await expect(uploadLink).toHaveCount(0);

        // 3. Already received: shows waiting for approval, NO upload link.
        hasConfig = false;
        reasons = [production("production_file_received", false), review];
        await page.goto(forecast);
        await expect(
            page.getByText(
                tr
                    ? "Üretim dosyanız alındı; santral onaylanınca kaydedilecek."
                    : "We have your production file; it is saved once the plant is approved.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(uploadLink).toHaveCount(0);

        // 4. EIC-only: NO upload link.
        reasons = [production("market_code", false), review];
        await page.goto(forecast);
        await expect(uploadLink).toHaveCount(0);

        // 5. Viewer: NO upload link.
        role = "viewer";
        reasons = [production("production_file", false), review];
        await page.goto(forecast);
        await expect(uploadLink).toHaveCount(0);

        // 6. Readings unavailable: NO upload link.
        role = "admin";
        readingsUnavailable = true;
        reasons = [production("production_file", false), review];
        await page.goto(forecast);
        await expect(uploadLink).toHaveCount(0);
    });
}
