import { accessibilityViolations } from "./support/accessibility";
import {
    missingForecast,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";
import { sessionAnswer } from "./support/session";
import type { Locator } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    adminUser,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    tenantRow,
    unlicensed800KwUnits,
} from "./support/workspace";

const forecast = plantPath + "/forecast/";
const assumed = {
    stations_in_service: 28,
    station_count: 28,
    panels_mwp: 122,
    since: null,
    whole_plant: false,
};
const panel = {
    id: 51,
    kind: "inverter",
    title: "Panel repair",
    notes: "",
    effect: "reduced_capacity",
    revision: 1,
    status: "active",
    starts_at: "2026-12-06T21:00:00Z",
    ends_at: null,
    expected_return_on: null as string | null,
    declared_configuration_id: 31,
    available_dc_mw: 122,
    stations_out: [],
    pending_request_id: null,
    pending_return_request_id: null,
    open_loss_question: "still_so" as "still_so" | "expected_return" | null,
    open_loss_next_ask_on: null as string | null,
    open_loss_answer_id: null as number | null,
    created_at: "2026-12-14T04:00:00Z",
    updated_at: "2026-12-14T04:00:00Z",
};
const stopped = {
    title: "Transformer fault",
    effect: "plant_stopped",
    starts_at: "2026-12-13T07:00:00Z",
    available_dc_mw: null,
};
const englishLine = "In service: 28/28 stations, 122 MWp";
const question = "Ongoing outages";
const cutoff = {
    en: "Changes recorded by 08:40 count in that morning's forecast. Later changes count the next morning.",
    tr: "Saat 08:40 ve öncesinde kaydedilen değişiklikler o sabahın tahminine, daha sonra kaydedilenler ertesi sabahın tahminine girer.",
};
const group = (page: Page, name = question) =>
    page.getByRole("region", { name, exact: true });
type Role = "admin" | "viewer" | "observing" | "editing";
type State = Omit<
    typeof assumed,
    "station_count" | "stations_in_service" | "since"
> & {
    station_count: number | null;
    stations_in_service: number | null;
    since: string | null;
};
async function site(
    page: Page,
    role: Role = "admin",
    language: "en" | "tr" = "en",
    small = false,
) {
    await page.clock.setFixedTime(new Date("2026-12-14T12:00:00Z"));
    const visit = role === "observing" || role === "editing";
    const current = visit ? accountWith(adminUser) : firstAccount;
    await mockApi(page, { account: { current } });
    const tenant = tenantRow({
        id: 1,
        name: "Sunfield Energy",
        role: role === "viewer" ? "viewer" : "admin",
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionAnswer(current, null),
                language,
                support: visit
                    ? {
                          visit_id: 71,
                          tenant_id: 1,
                          workspace: tenant.name,
                          editing: role === "editing",
                          ends_at: "2026-12-14T12:30:00Z",
                      }
                    : null,
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({ json: paged([tenant]) }),
    );
    const pv = {
        ...plant,
        display_units: small ? unlicensed800KwUnits : plant.display_units,
        capacity: {
            ...plant.capacity,
            rows: [
                {
                    ...plant.capacity.rows[0],
                    dc_capacity_mw: small ? 0.5 : 130.48,
                    inverter_station_count: small ? null : 28,
                },
            ],
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: pv, reminder: null }]),
        }),
    );
    await page.route("**/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([pv]) }),
    );
    const data = {
        state: assumed as State | null,
        stopped: false,
        fullStop: false,
        missing: false,
        zeroPrice: false,
        today: false,
        closed: false,
        endedFromProduction: false,
        resting: false,
        question: "still_so" as "still_so" | "expected_return",
        expectedReturnOn: null as string | null,
        answerId: null as number | null,
        nextAskOn: "2026-12-21",
        pending: false,
        limit: false,
        failed: 0,
        block: Promise.resolve(),
        reads: 0,
        forecasts: 0,
        writes: [] as { path: string; body: Record<string, unknown> }[],
        response: "ok" as "ok" | "lost" | "conflict",
    };
    await page.route("**/plants/21/forecast/**", (route) => {
        data.forecasts++;
        const date = new URL(route.request().url()).searchParams.get("date")!;
        const result = publishedForecast(60);
        return route.fulfill({
            json: data.missing
                ? missingForecast(date)
                : {
                      ...result,
                      date,
                      assumed_state: data.state,
                      outage_scenario: data.stopped
                          ? {
                                status: "estimated",
                                result: { ...result.result, energy_mwh: 0 },
                                incidents: [],
                            }
                          : null,
                  },
        });
    });
    await page.route("**/plants/21/outages/**", async (route) => {
        const url = new URL(route.request().url());
        if (route.request().method() !== "GET") return route.fallback();
        data.reads++;
        await data.block;
        if (data.failed)
            return route.fulfill({
                status: data.failed,
                json: {
                    message: "Outage read failed",
                    code:
                        data.failed === 403
                            ? "permission_denied"
                            : "server_error",
                },
            });
        const scoped = url.searchParams.get("scope") === "open_loss";
        const row = {
            ...panel,
            available_dc_mw: small ? 0.4505 : 122,
            expected_return_on: data.closed ? null : data.expectedReturnOn,
            pending_request_id: data.pending ? 9 : null,
            pending_return_request_id: data.pending ? 9 : null,
            open_loss_question:
                data.closed || data.resting ? null : data.question,
            open_loss_next_ask_on:
                !data.closed && data.resting ? data.nextAskOn : null,
            open_loss_answer_id: data.closed
                ? null
                : (data.answerId ?? (data.resting ? 91 : null)),
            ...(data.today
                ? {
                      starts_at: "2026-12-13T21:00:00Z",
                      effect: "stations_out",
                      stations_out: [4, 10],
                      available_dc_mw: null,
                  }
                : {}),
            ...(data.fullStop ? stopped : {}),
            ...(data.closed
                ? {
                      status: "resolved",
                      ends_at: "2026-12-13T21:00:00Z",
                      ended_from_production: data.endedFromProduction,
                      revision: 2,
                  }
                : {}),
        };
        return route.fulfill({
            json: {
                ...paged(data.closed && scoped ? [] : [row]),
                can_propose: role === "viewer" && !data.limit,
                proposal_unavailable_reason: data.limit
                    ? "pending_request_limit"
                    : null,
                ...(data.zeroPrice && {
                    zero_price_hours: {
                        periods: [
                            {
                                starts_at: "2026-12-15T06:00:00Z",
                                ends_at: "2026-12-15T09:00:00Z",
                            },
                        ],
                        energy_mwh: 41.2,
                    },
                }),
            },
        });
    });
    await page.route(
        /\/plants\/21\/(outages\/51\/resolve|change-requests\/incidents)\/$/,
        async (route) => {
            const request = route.request();
            expect(request.method()).toBe("POST");
            data.writes.push({
                path: new URL(request.url()).pathname,
                body: request.postDataJSON(),
            });
            if (visit) expect(request.headers()["x-support-visit"]).toBe("71");
            if (role === "observing")
                return route.fulfill({
                    status: 403,
                    json: {
                        code: "support_read_only",
                        message: "Read-only visit",
                    },
                });
            if (data.response === "lost") {
                data.response = "ok";
                return route.abort("failed");
            }
            if (role === "viewer") {
                data.pending = true;
                return route.fulfill({
                    status: 201,
                    json: { id: 9, status: "pending", kind: "incident" },
                });
            }
            data.closed = true;
            const saved = {
                ...panel,
                status: "resolved",
                revision: 2,
                ends_at: "2026-12-13T21:00:00Z",
            };
            if (data.response === "conflict")
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "incident_revision_changed",
                        message: "Changed",
                        current: saved,
                    },
                });
            return route.fulfill({ json: saved });
        },
    );
    await page.route(
        /\/plants\/21\/outages\/\d+\/still-open\/$/,
        async (route) => {
            const request = route.request();
            expect(request.method()).toBe("POST");
            data.writes.push({
                path: new URL(request.url()).pathname,
                body: request.postDataJSON(),
            });
            if (visit) expect(request.headers()["x-support-visit"]).toBe("71");
            if (role === "observing")
                return route.fulfill({
                    status: 403,
                    json: {
                        code: "support_read_only",
                        message:
                            language === "tr"
                                ? "Düzenleme kapalı. Açıp yeniden deneyin."
                                : "Editing is off. Turn it on, then try again.",
                    },
                });
            if (data.response === "lost") {
                data.response = "ok";
                return route.abort("failed");
            }
            if (data.closed)
                return route.fulfill({
                    status: 400,
                    json: {
                        code: "incident_closed",
                        message: "Outage already closed.",
                    },
                });
            if (data.response === "conflict")
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "incident_revision_changed",
                        message: "Changed",
                        current: {
                            ...panel,
                            revision: 2,
                            open_loss_question: "still_so",
                            open_loss_next_ask_on: null,
                            open_loss_answer_id: null,
                        },
                    },
                });
            data.resting = true;
            if (data.question === "expected_return")
                data.expectedReturnOn = null;
            data.answerId = (data.answerId ?? 90) + 1;
            return route.fulfill({
                status: 200,
                json: {
                    ...panel,
                    ...(data.fullStop ? stopped : {}),
                    expected_return_on: data.expectedReturnOn,
                    open_loss_question: null,
                    open_loss_next_ask_on: data.nextAskOn,
                    open_loss_answer_id: data.answerId,
                },
            });
        },
    );
    return data;
}

async function expectReturnDays(
    form: Locator,
    language: "en" | "tr",
    yesterday: string,
) {
    const en = language === "en";
    const choice = (name: string) =>
        form.getByRole("radio", { name, exact: true });
    await expect(choice(en ? "Today" : "Bugün")).toBeFocused();
    await expect(choice(en ? "Today" : "Bugün")).toBeChecked();
    await expect(choice(en ? "Tomorrow" : "Yarın")).toBeVisible();
    await choice(en ? "An earlier day" : "Daha önceki bir gün").check();
    const day = form.getByLabel(
        en ? "Back in service on" : "Devreye girdiği gün",
    );
    await expect(day).toHaveValue(yesterday);
    await expect(day).toHaveAttribute("min", "2026-12-08");
    await expect(day).toHaveAttribute("max", yesterday);
}

for (const [language, width, role] of [
    ["en", 390, "admin"],
    ["tr", 390, "viewer"],
    ["en", 1280, "viewer"],
    ["tr", 1280, "admin"],
] as const) {
    test(`forecast and outage answers in ${language} at ${width}px for ${role}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 850 });
        const data = await site(page, role, language);
        const en = language === "en";
        const admin = role === "admin";
        const line = en ? englishLine : "Devrede: 28/28 istasyon, 122 MWp";
        await page.goto(forecast);
        await expect(page.getByText(line, { exact: true })).toBeVisible();
        const region = group(page, en ? question : "Devam eden kesintiler");
        const still = region.getByRole("button", {
            name: en ? "Still so" : "Hâlâ böyle",
        });
        const backLabel = en ? "Back in service" : "Yeniden devrede";
        const checkTargetsAndLayout = async (
            scope: ReturnType<typeof group>,
        ) => {
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBe(0);
            expect(
                await scope
                    .locator(
                        "button,input:not([type=radio]),label:has([type=radio]),textarea",
                    )
                    .evaluateAll((nodes) =>
                        nodes.every(
                            (n) => n.getBoundingClientRect().height >= 44,
                        ),
                    ),
            ).toBe(true);
            expect(await accessibilityViolations(page)).toEqual([]);
        };
        if (admin) {
            // Asked state on Forecast: overflow, target sizes and accessibility.
            await expect(still).toBeVisible();
            const prompt = region.getByText(
                en
                    ? "Panel capacity in service is recorded as 122 MWp since 7 Dec 2026. Still so?"
                    : "7 Aralık 2026 tarihinden beri devredeki panel gücü 122 MWp olarak kayıtlı. Hâlâ böyle mi?",
                { exact: true },
            );
            await expect(prompt).toBeVisible();
            expect(await prompt.textContent()).toContain(
                en ? "7\u00a0Dec\u00a02026" : "7\u00a0Aralık\u00a02026",
            );
            await expect(
                region.getByText(cutoff[language], { exact: true }),
            ).toHaveCount(0);
            await checkTargetsAndLayout(region);

            // Answer week 1 on Forecast (previous_answer_id: null).
            await still.click();
            const savedText = en
                ? "Panel repair: Saved."
                : "Panel repair: Kaydedildi.";
            await expect(
                page.getByRole("status").filter({ hasText: savedText }),
            ).toBeFocused();
            await expect(still).toHaveCount(0);
            await expect(
                region.getByText(
                    en
                        ? "Panel capacity in service is recorded as 122 MWp since 7 Dec 2026."
                        : "7 Aralık 2026 tarihinden beri devredeki panel gücü 122 MWp olarak kayıtlı.",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(
                region.getByRole("button", { name: backLabel, exact: true }),
            ).toBeVisible();
            expect(data.writes).toHaveLength(1);
            expect(data.writes[0]!.path).toContain("/outages/51/still-open/");
            expect(data.writes[0]!.body).toEqual({
                expected_revision: 1,
                question: "still_so",
                previous_answer_id: null,
            });
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBe(0);
            expect(await accessibilityViolations(page)).toEqual([]);

            // Stay resting through a Forecast reload and navigation to Outages without resetting the mock.
            await page.reload();
            await expect(page.getByText(line, { exact: true })).toBeVisible();
            await expect(still).toHaveCount(0);
            await expect(
                region.getByRole("button", { name: backLabel, exact: true }),
            ).toBeVisible();
            await expect(
                page.getByRole("status").filter({ hasText: savedText }),
            ).toHaveCount(0);

            await page.goto(plantPath + "/outages/");
            const record = card(page, panel.title);
            await expect(region).toHaveCount(0);
            await expect(
                record.getByText(
                    en
                        ? /Confirmed as|ask again/
                        : /Sürdüğü onaylandı|soracağız/,
                ),
            ).toHaveCount(0);
            const cardReturn = record.getByRole("button", {
                name: backLabel,
                exact: true,
            });
            await expect(cardReturn).toBeVisible();
            expect(
                (await cardReturn.boundingBox())!.height,
            ).toBeGreaterThanOrEqual(44);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBe(0);
            expect(await accessibilityViolations(page)).toEqual([]);

            await page.reload();
            await expect(region).toHaveCount(0);

            // Day 8 returns with the non-null previous_answer_id (91) inside the outage card and answering submits it.
            await page.clock.setFixedTime(new Date("2026-12-21T12:00:00Z"));
            data.resting = false;
            data.nextAskOn = "2026-12-28";
            await page.reload();
            const cardStill = record.getByRole("button", {
                name: en ? "Still so" : "Hâlâ böyle",
                exact: true,
            });
            await expect(region).toHaveCount(0);
            await expect(cardStill).toBeVisible();
            await checkTargetsAndLayout(record);
            await cardStill.click();
            await expect(
                page.getByRole("status").filter({ hasText: savedText }),
            ).toBeFocused();
            await expect(cardStill).toHaveCount(0);
            expect(data.writes).toHaveLength(2);
            expect(data.writes[1]!.body).toEqual({
                expected_revision: 1,
                question: "still_so",
                previous_answer_id: 91,
            });
            await expect(cardReturn).toBeVisible();

            // Day 15 wakes the question again to test the return form inside the card on Outages.
            await page.clock.setFixedTime(new Date("2026-12-28T12:00:00Z"));
            data.resting = false;
            await page.reload();
            await expect(cardStill).toBeVisible();
            await cardReturn.click();
            await expectReturnDays(record, language, "2026-12-27");
            await checkTargetsAndLayout(record);
            await record
                .getByRole("button", {
                    name: en ? "Close" : "Vazgeç",
                    exact: true,
                })
                .click();
            await expect(cardReturn).toBeFocused();
            await page.clock.setFixedTime(new Date("2026-12-14T12:00:00Z"));
            await page.reload();
        } else {
            for (const screen of ["forecast", "outages"] as const) {
                if (screen === "outages")
                    await page.goto(plantPath + "/outages/");
                const container =
                    screen === "forecast" ? region : card(page, panel.title);
                if (screen === "outages") await expect(region).toHaveCount(0);
                const containerStill = container.getByRole("button", {
                    name: en ? "Still so" : "Hâlâ böyle",
                });
                const containerBack = container.getByRole("button", {
                    name: backLabel,
                    exact: true,
                });
                const prompt = container.getByText(
                    en
                        ? "Panel capacity in service is recorded as 122 MWp since 7 Dec 2026."
                        : "7 Aralık 2026 tarihinden beri devredeki panel gücü 122 MWp olarak kayıtlı.",
                    { exact: true },
                );
                if (screen === "forecast") {
                    await expect(prompt).toBeVisible();
                    expect(await prompt.textContent()).toContain(
                        en ? "7\u00a0Dec\u00a02026" : "7\u00a0Aralık\u00a02026",
                    );
                } else {
                    await expect(prompt).toHaveCount(0);
                    await expect(
                        container.getByText(
                            en ? "Still so?" : "Hâlâ böyle mi?",
                            { exact: true },
                        ),
                    ).toHaveCount(0);
                }
                await expect(containerStill).toHaveCount(0);
                await expect(containerBack).toBeVisible();
                await expect(
                    container.getByText(cutoff[language], { exact: true }),
                ).toHaveCount(0);
                await expect(
                    page.getByText(
                        en
                            ? "Proposals count once a workspace administrator approves them."
                            : "Öneriler, bir çalışma alanı yöneticisi onayladığında hesaba katılır.",
                    ),
                ).toHaveCount(0);
                await checkTargetsAndLayout(container);

                await containerBack.click();
                await expectReturnDays(container, language, "2026-12-13");
                await checkTargetsAndLayout(container);
                await container
                    .getByRole("button", {
                        name: en ? "Close" : "Vazgeç",
                        exact: true,
                    })
                    .click();
                await expect(containerBack).toBeFocused();
            }
            // Resting card for a viewer omits the resting line and keeps "Back in service" / "Yeniden devrede".
            data.resting = true;
            await page.reload();
            const record = card(page, panel.title);
            await expect(region).toHaveCount(0);
            await expect(
                record.getByText(
                    en
                        ? /Confirmed as|ask again/
                        : /Sürdüğü onaylandı|soracağız/,
                ),
            ).toHaveCount(0);
            const cardPropose = record.getByRole("button", {
                name: backLabel,
                exact: true,
            });
            await expect(cardPropose).toBeVisible();
            expect(
                (await cardPropose.boundingBox())!.height,
            ).toBeGreaterThanOrEqual(44);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBe(0);
            expect(await accessibilityViolations(page)).toEqual([]);
            data.resting = false;
            await page.reload();
        }
        const record = card(page, panel.title);
        const cardBack = record.getByRole("button", {
            name: backLabel,
            exact: true,
        });
        await cardBack.click();
        await record
            .getByRole("button", {
                name: admin
                    ? en
                        ? "Save"
                        : "Kaydet"
                    : en
                      ? "Send for approval"
                      : "Onaya gönder",
            })
            .click();
        if (admin) {
            await expect(
                page.getByRole("status").filter({
                    hasText: en
                        ? "Panel repair: Saved."
                        : "Panel repair: Kaydedildi.",
                }),
            ).toBeFocused();
            await expect(region).toHaveCount(0);
            await expect(
                page.getByText(cutoff[language], { exact: true }),
            ).toHaveCount(0);
        } else {
            await expect(record.getByRole("link")).toBeVisible();
            await expect(cardBack).toHaveCount(0);
        }
        expect(data.writes).toHaveLength(admin ? 3 : 1);
        const { path, body } = data.writes[data.writes.length - 1]!;
        expect(
            path.endsWith(
                admin ? "/outages/51/resolve/" : "/change-requests/incidents/",
            ),
        ).toBe(true);
        expect(Date.parse(String(body.ends_at))).toBe(
            Date.parse("2026-12-13T21:00:00Z"),
        );
        expect(body.expected_revision).toBe(1);
        if (!admin)
            expect(body).toMatchObject({
                action: "resolve",
                incident_id: 51,
                idempotency_key: expect.any(String),
            });
        await page.goto(forecast);
        await expect(page.getByText(line, { exact: true })).toBeVisible();
        if (admin) await expect(region).toHaveCount(0);
        else await expect(region.getByRole("link")).toBeVisible();
    });
}

for (const language of ["en", "tr"] as const) {
    const en = language === "en";
    test(
        "the forecast keeps the loss or return date together in " + language,
        async ({ page }) => {
            await page.setViewportSize({ width: 390, height: 850 });
            const data = await site(page, "admin", language);
            data.closed = true;
            data.state = {
                ...assumed,
                panels_mwp: 130.48,
                whole_plant: true,
                since: "2026-12-14",
            };
            await page.goto(forecast);
            await expect(page.getByText(/In service:|Devrede:/)).toHaveCount(0);
            await page.clock.setFixedTime(new Date("2027-01-04T12:00:00Z"));
            data.state = {
                ...assumed,
                stations_in_service: 27,
                panels_mwp: 125.82,
                since: "2027-01-03",
            };
            await page.goto(forecast + "?date=2027-01-05");
            const partial = page.getByText(
                en
                    ? "In service: 27/28 stations, 125.82 MWp (since 3 Jan)"
                    : "Devrede: 27/28 istasyon, 125,82 MWp (3 Oca tarihinden beri)",
                { exact: true },
            );
            await expect(partial).toBeVisible();
            expect(await partial.textContent()).toContain(
                en ? "3\u00a0Jan" : "3\u00a0Oca",
            );
            data.stopped = true;
            await page.reload();
            await expect(page.locator(".day-total")).toContainText(/0[.,]00/);
            await expect(page.getByText(/27\/28/)).toHaveCount(0);
            data.stopped = false;
            data.state = { ...data.state, since: "2027-01-05" };
            await page.reload();
            await expect(
                page.getByText(
                    en
                        ? "In service: 27/28 stations, 125.82 MWp"
                        : "Devrede: 27/28 istasyon, 125,82 MWp",
                    { exact: true },
                ),
            ).toBeVisible();
        },
    );

    test(
        "a saved return omits retired morning cutoff text in " + language,
        async ({ page }) => {
            await site(page, "admin", language);
            await page.goto(forecast);
            await page
                .getByRole("button", {
                    name: en ? "Back in service" : "Yeniden devrede",
                    exact: true,
                })
                .click();
            await page
                .getByRole("button", {
                    name: en ? "Save" : "Kaydet",
                })
                .click();
            const receipt = page
                .getByRole("main")
                .getByText(
                    en ? "Panel repair: Saved." : "Panel repair: Kaydedildi.",
                    { exact: true },
                );
            await expect(receipt).toBeFocused();
            await expect(
                page.getByText(cutoff[language], { exact: true }),
            ).toHaveCount(0);
        },
    );

    test(
        "a pending return offers only its approval link in " + language,
        async ({ page }) => {
            await page.setViewportSize({ width: 390, height: 850 });
            await site(page, "viewer", language);
            await page.goto(forecast);
            await page
                .getByRole("button", {
                    name: en ? "Back in service" : "Yeniden devrede",
                    exact: true,
                })
                .click();
            await page
                .getByRole("button", {
                    name: en ? "Send for approval" : "Onaya gönder",
                })
                .click();
            const receipt = page
                .getByRole("main")
                .getByText(
                    en
                        ? "Sent for approval. The forecast stays as it is until an administrator approves."
                        : "Onaya gönderildi. Yönetici onaylayana kadar tahmin değişmez.",
                    {
                        exact: true,
                    },
                );
            await expect(receipt).toBeFocused();
            for (const view of ["forecast", "outages"] as const) {
                if (view === "outages")
                    await page.goto(plantPath + "/outages/");
                const pending =
                    view === "forecast"
                        ? page.getByRole("region").filter({
                              has: page.getByRole("link", {
                                  name: /Panel repair/,
                              }),
                          })
                        : card(page, panel.title);
                const link = pending.getByRole("link", {
                    name: /Panel repair/,
                });
                await expect(link).toHaveText(
                    en
                        ? "Waiting for approval · View"
                        : "Onay bekliyor · Görüntüle",
                );
                await expect(pending.getByRole("button")).toHaveCount(0);
                await expect(
                    pending.getByText(/Still so\?|Hâlâ böyle mi\?/),
                ).toHaveCount(0);
                await expect(receipt).toBeVisible();
                const bounds = await link.boundingBox();
                expect(bounds!.height).toBeGreaterThanOrEqual(44);
                expect(bounds!.width).toBeGreaterThanOrEqual(44);
            }
        },
    );
}

test("Outages asks about a loss on the next page in Turkish inside its card first", async ({
    page,
}) => {
    await site(page, "admin", "tr");
    await page.route("**/plants/21/outages/", (route) =>
        route.fulfill({
            json: {
                ...paged(
                    Array.from({ length: 50 }, (_, i) => ({
                        ...panel,
                        id: i + 1,
                        title: `Kapanan ${i + 1}`,
                        status: "resolved",
                        starts_at: "2026-12-10T21:00:00Z",
                        ends_at: "2026-12-11T21:00:00Z",
                    })),
                ),
                count: 51,
                next: route.request().url() + "?page=2",
            },
        }),
    );
    await page.goto(plantPath + "/outages/");
    await expect(group(page, "Devam eden kesintiler")).toHaveCount(0);
    const firstCard = page.locator("article.provenance").first();
    await expect(
        firstCard.getByRole("heading", { name: panel.title, exact: true }),
    ).toBeVisible();
    await expect(
        firstCard.getByText("Devrede kalan panel gücü: 122\u00a0MWp", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        firstCard.getByText("Hâlâ böyle mi?", { exact: true }),
    ).toBeVisible();
    await expect(
        firstCard.getByRole("button", { name: "Hâlâ böyle", exact: true }),
    ).toBeVisible();
    await expect(firstCard).not.toContainText(
        "devredeki panel gücü 122 MWp olarak kayıtlı",
    );
    await expect(firstCard).not.toContainText(cutoff.tr);
});

for (const role of ["admin", "viewer"] as const) {
    test(`the ${role} return shows only its own receipt while the workspace refreshes`, async ({
        page,
    }) => {
        await site(page, role);
        const admin = role === "admin";
        await page.goto(plantPath + "/outages/");
        const record = card(page, panel.title);
        await record
            .getByText(admin ? "Back in service" : "Back in service", {
                exact: true,
            })
            .click();
        const gate = Promise.withResolvers<void>();
        await page.route("**/api/tenants/", async (route) => {
            await gate.promise;
            await route.fallback();
        });
        try {
            await record
                .getByText(admin ? "Save" : "Send for approval")
                .click();
            if (admin)
                await expect(
                    record.getByRole("button", {
                        name: "Back in service",
                        exact: true,
                    }),
                ).toHaveCount(0);
            else await expect(record.getByRole("link")).toBeVisible();
            await expect(
                page.getByText("This record was already updated."),
            ).toHaveCount(0);
            await expect(
                page.getByRole("button", { name: "Report outage" }),
            ).toBeDisabled();
        } finally {
            gate.resolve();
        }
        await expect(
            page.getByRole("status").filter({
                hasText: admin
                    ? "Panel repair: Saved."
                    : "Sent for approval. The forecast stays as it is until an administrator approves.",
            }),
        ).toBeFocused();
    });
}

for (const screen of ["forecast", "outages"] as const) {
    test(`a failed Still so check on ${screen} offers one error and a retry`, async ({
        page,
    }) => {
        const data = await site(page, "admin");
        await page.goto(plantPath + "/" + screen + "/");
        const scope =
            screen === "forecast" ? group(page) : card(page, panel.title);
        const still = scope.getByRole("button", { name: "Still so" });
        await expect(still).toBeVisible();
        await page.route(
            "**/plants/21/outages/51/still-open/",
            (route) => route.abort("internetdisconnected"),
            { times: 1 },
        );
        await still.click();
        const error = scope.getByRole("alert").filter({
            hasText:
                "It is not known whether “Still so” was saved. Check before you send it again.",
        });
        await expect(error).toBeFocused();
        await expect(error).toHaveCount(1);
        if (screen === "forecast")
            await expect(page.getByText(englishLine)).toBeVisible();
        await expect(still).toBeEnabled();
        await still.click();
        await expect(
            page.getByRole("status").filter({
                hasText: "Panel repair: Saved.",
            }),
        ).toBeFocused();
        await expect(error).toHaveCount(0);
        expect(data.writes).toHaveLength(1);
    });
}

test("forecast state follows the displayed figure, date and plant units", async ({
    page,
}) => {
    const data = await site(page, "admin", "en", true);
    data.state = {
        ...assumed,
        stations_in_service: null,
        station_count: null,
        panels_mwp: 0.4505,
        since: null,
    };
    await page.goto(forecast);
    await expect(
        page.getByText("In service: 450.5 kWp", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(group(page)).toContainText("450.5 kWp");
    data.state = { ...data.state, panels_mwp: 0.5, whole_plant: true };
    await page.reload();
    await expect(page.getByText(/In service:|Assumes:/)).toHaveCount(0);
    data.state = {
        ...data.state,
        station_count: 1,
        stations_in_service: 1,
        since: "2026-12-14",
    };
    await page.reload();
    await expect(page.getByText(/In service:|Assumes:/)).toHaveCount(0);
    data.stopped = true;
    await page.reload();
    await expect(page.getByText(/In service:|Assumes:/)).toHaveCount(0);
    data.stopped = false;
    data.state = null;
    await page.reload();
    await expect(group(page)).toBeVisible();
    await expect(
        page.getByText(/In service:|Assumes:|unavailable assumption/),
    ).toHaveCount(0);
    data.today = true;
    data.missing = true;
    await page.goto(forecast + "?date=2026-12-14");
    await expect(group(page)).toContainText(
        "Inverter stations 4, 10 out since 14 Dec 2026. Still out?",
    );
    await expect(group(page).getByRole("button")).toHaveText([
        "Still out",
        "Back in service",
    ]);
    await page.goto(forecast + "?date=2026-12-13");
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-12-13",
    );
    await expect(group(page)).toHaveCount(0);
});

test("ongoing loss questions, stop notice and zero-price line stand above the chart", async ({
    page,
}) => {
    const data = await site(page);
    data.zeroPrice = true;
    await page.route("**/plants/21/outage-candidates/", (route) =>
        route.fulfill({
            json: {
                ...paged([
                    {
                        id: 3,
                        revision: 1,
                        kind: "full_stop",
                        review_status: "pending",
                        starts_at: "2026-12-13T07:00:00Z",
                        ends_at: null,
                        observed_through: "2026-12-13T11:00:00Z",
                    },
                ]),
            },
        }),
    );
    const tops = async (parts: Locator[]) => {
        const found: number[] = [];
        for (const part of parts) {
            await expect(part).toBeVisible();
            found.push((await part.boundingBox())!.y);
        }
        return found;
    };
    const zeroPrice = page
        .locator(".notice.warning")
        .filter({ hasText: "The price is zero tomorrow 09:00–12:00" });
    const stop = page.getByText(/^No production since/);

    await page.goto(forecast);
    await expect(group(page)).toBeVisible();
    const shown = await tops([
        page.getByText("Tomorrow, Tuesday 15 December"),
        page.locator(".day-total"),
        group(page),
        stop,
        zeroPrice,
        page.getByRole("img", { name: "Hourly production (MWh)" }),
        page.getByRole("table", { name: "Hourly values" }),
    ]);
    expect(shown).toEqual(shown.toSorted((a, b) => a - b));

    data.missing = true;
    await page.reload();
    await expect(group(page)).toBeVisible();
    const missing = await tops([
        page.getByText("No forecast for this day."),
        group(page),
        stop,
        zeroPrice,
    ]);
    expect(missing).toEqual(missing.toSorted((a, b) => a - b));
});

test("the forecast stays visible while the open record loads or is refused", async ({
    page,
}) => {
    const data = await site(page);
    const gate = Promise.withResolvers<void>();
    data.block = gate.promise;
    await page.goto(forecast, { waitUntil: "domcontentloaded" });
    const line = page.getByText(englishLine);
    await expect(line).toBeVisible();
    const stat = page.locator(".day-total").first();
    const position = await stat.boundingBox();
    await expect(group(page)).toHaveCount(0);
    await expect(page.getByText("Loading section…")).toHaveCount(0);
    gate.resolve();
    await expect(group(page)).toBeVisible();
    expect(await stat.boundingBox()).toEqual(position);
    const top = (await group(page).boundingBox())!.y;
    expect(top).toBeGreaterThan(position!.y);
    expect(top).toBeLessThan(
        (await page
            .getByRole("img", { name: "Hourly production (MWh)" })
            .boundingBox())!.y,
    );
    for (const status of [500, 403]) {
        data.failed = status;
        const response = page.waitForResponse(
            (r) =>
                r.url().includes("/outages/?scope=open_loss") &&
                r.status() === status,
        );
        await page.reload();
        await response;
        await expect(line).toBeVisible();
        await expect(group(page)).toHaveCount(0);
        await expect(page.getByText("Outage read failed")).toHaveCount(0);
    }
});

test("stale answers and uncertain proposals reconcile with live records", async ({
    page,
}) => {
    const data = await site(page, "viewer");
    await page.goto(forecast);
    await expect(group(page)).toBeVisible();
    data.limit = true;
    await page.reload();
    await expect(group(page)).toContainText("Too many of your change requests");
    await expect(group(page).getByText("Back in service")).toHaveCount(0);
    data.limit = false;
    await page.reload();
    await group(page).getByText("Back in service").click();
    data.response = "lost";
    await group(page).getByText("Send for approval").click();
    await expect(page.getByText("Outcome unknown")).toBeVisible();
    await group(page).getByText("Send for approval").click();
    await expect(group(page).getByRole("link")).toBeVisible();
    expect(data.writes[1]!.body.idempotency_key).toBe(
        data.writes[0]!.body.idempotency_key,
    );
    await expect(group(page).getByText("Still so")).toHaveCount(0);
    data.pending = false;
    await page.reload();
    await expect(
        group(page).getByRole("button", {
            name: "Back in service",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        group(page).getByRole("button", { name: "Still so", exact: true }),
    ).toHaveCount(0);
});

test("a return checks the current revision and respects support editing", async ({
    page,
}) => {
    for (const role of ["observing", "editing", "admin"] as const) {
        const data = await site(page, role);
        await page.goto(forecast);
        await expect(group(page)).toBeVisible();
        await group(page)
            .getByRole("button", { name: "Still so", exact: true })
            .click();
        if (role === "observing") {
            await expect(
                page.locator(".support-strip-message").filter({
                    hasText: "Editing is off. Turn it on, then try again.",
                }),
            ).toBeVisible();
            await expect(group(page).getByRole("alert")).toHaveCount(0);
            await expect(
                page.getByRole("switch", { name: "Editing", exact: true }),
            ).toBeFocused();
            await expect(
                group(page).getByRole("button", {
                    name: "Still so",
                    exact: true,
                }),
            ).toBeVisible();
        } else {
            await expect(
                page.getByRole("status").filter({
                    hasText: "Panel repair: Saved.",
                }),
            ).toBeFocused();
            await expect(
                group(page).getByRole("button", {
                    name: "Still so",
                    exact: true,
                }),
            ).toHaveCount(0);
            await expect(
                group(page).getByRole("button", {
                    name: "Back in service",
                    exact: true,
                }),
            ).toBeVisible();
            data.resting = false;
            await page.reload();
        }
        await group(page).getByText("Back in service", { exact: true }).click();
        if (role === "admin") data.response = "conflict";
        await group(page).getByText("Save").click();
        if (role === "observing")
            await expect(page.getByText("Read-only visit")).toBeVisible();
        else {
            await expect(
                page
                    .getByRole("main")
                    .getByText(
                        role === "admin"
                            ? "Panel repair: This record was already updated."
                            : "Panel repair: Saved.",
                    ),
            ).toBeFocused();
            await expect(group(page)).toHaveCount(0);
            await expect(page.getByText(englishLine)).toBeVisible();
        }
        expect(data.writes).toHaveLength(2);
        await page.unrouteAll({ behavior: "wait" });
    }
});

for (const language of ["en", "tr"] as const) {
    test(`the pending link names the visible action and record in ${language}`, async ({
        page,
    }) => {
        const data = await site(page, "viewer", language);
        data.pending = true;
        await page.goto(forecast);
        const en = language === "en";
        const region = group(page, en ? question : "Devam eden kesintiler");
        await expect(region.getByRole("link")).toHaveAccessibleName(
            en
                ? "Waiting for approval · View (Panel repair)"
                : "Onay bekliyor · Görüntüle (Panel repair)",
        );
        await expect(region.getByRole("button")).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}
const outages = plantPath + "/outages/";
const station = {
    ...panel,
    id: 52,
    title: "Station repairs",
    effect: "stations_out",
    stations_out: [4],
    available_dc_mw: null,
};
const card = (page: Page, title: string) =>
    page.getByRole("article").filter({
        has: page.getByRole("heading", { name: title, exact: true }),
    });
const loss = (page: Page, title: string) =>
    page.getByRole("group", { name: title, exact: true });
const panelLoss = (page: Page) => loss(page, panel.title);

test("Forecast announces only the matching return when the loss read lands last", async ({
    page,
}) => {
    const data = await site(page, "viewer");
    await page.goto(forecast);
    const row = panelLoss(page);
    await row.getByText("Back in service").click();
    const gate = Promise.withResolvers<void>();
    data.block = gate.promise;
    const refreshed = page.waitForResponse("**/api/tenants/");
    const live = page.locator("[data-live-region]");
    try {
        await row.getByText("Send for approval").click();
        await refreshed;
        await expect(live).toBeEmpty();
        await expect(row.getByText("Back in service")).toBeDisabled();
        // Let the save finish before queued query notifications reach the screen.
        await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1_000));
    } finally {
        gate.resolve();
    }
    await expect(live).toHaveText(
        "Sent for approval. The forecast stays as it is until an administrator approves.",
    );
    await page.clock.resume();
    await expect(row.getByRole("link")).toHaveAttribute(
        "href",
        "/app/w/1/inbox/?request=9",
    );
    await expect(row.getByRole("status")).toBeFocused();
    await expect(live).toHaveText(
        "Sent for approval. The forecast stays as it is until an administrator approves.",
    );
    expect(data.writes).toHaveLength(1);
});

test("Forecast tells a member's station losses apart while their requests wait for approval", async ({
    page,
}) => {
    await site(page, "viewer");
    await page.route("**/plants/21/outages/**", (route) =>
        route.fulfill({
            json: {
                ...paged([
                    {
                        ...station,
                        pending_request_id: 8,
                        pending_return_request_id: 8,
                    },
                    {
                        ...station,
                        id: 53,
                        title: "Fuse change",
                        stations_out: [7],
                        pending_request_id: 9,
                    },
                ]),
                can_propose: true,
                proposal_unavailable_reason: null,
            },
        }),
    );
    await page.goto(forecast);
    for (const [title, number, request] of [
        [station.title, 4, 8],
        ["Fuse change", 7, 9],
    ] as const) {
        const row = loss(page, title);
        await expect(
            row.getByText(`Inverter station ${number} out since 7 Dec 2026.`, {
                exact: true,
            }),
        ).toBeVisible();
        await expect(row.getByRole("link")).toHaveAttribute(
            "href",
            "/app/w/1/inbox/?request=" + request,
        );
        await expect(row.getByRole("button")).toHaveCount(0);
    }
});

for (const screen of ["outages", "forecast"] as const) {
    test(`${screen} retires a matched receipt when the return stops waiting`, async ({
        page,
    }) => {
        const data = await site(page, "viewer");
        await page.goto(plantPath + "/" + screen + "/");
        const row =
            screen === "forecast" ? panelLoss(page) : card(page, panel.title);
        await row.getByText("Back in service").click();
        await row.getByText("Send for approval").click();
        await expect(row.getByRole("link")).toHaveAttribute(
            "href",
            "/app/w/1/inbox/?request=9",
        );
        await expect(
            row.getByText(
                "Sent for approval. The forecast stays as it is until an administrator approves.",
            ),
        ).toBeVisible();
        data.pending = false;
        data.closed = screen === "forecast";
        await page.clock.setFixedTime(new Date("2026-12-14T12:10:00Z"));
        await page.evaluate(() =>
            document.dispatchEvent(
                new Event("visibilitychange", { bubbles: true }),
            ),
        );
        if (data.closed) await expect(row).toHaveCount(0);
        else await expect(row.getByText("Back in service")).toBeEnabled();
        await expect(
            page
                .getByRole("main")
                .getByText(
                    "Sent for approval. The forecast stays as it is until an administrator approves.",
                ),
        ).toHaveCount(0);
        expect(data.writes).toHaveLength(1);
    });
}

test("each partial loss has one named question inside its card and one return action across pages", async ({
    page,
}) => {
    const data = await site(page);
    await page.route("**/plants/21/outages/", (route) =>
        route.fulfill({
            json: {
                ...paged(
                    Array.from({ length: 50 }, (_, i) => ({
                        ...panel,
                        id: i + 1,
                        title: "Closed " + i,
                        starts_at: "2026-12-10T21:00:00Z",
                        ends_at: "2026-12-11T21:00:00Z",
                        status: "resolved",
                    })),
                ),
                count: 52,
                next: route.request().url() + "?page=2",
            },
        }),
    );
    await page.route("**/outages/?page=2", (route) =>
        route.fulfill({
            json: {
                ...paged([
                    station,
                    {
                        ...panel,
                        open_loss_question: data.resting ? null : "still_so",
                        open_loss_next_ask_on: data.resting
                            ? "2026-12-21"
                            : null,
                        open_loss_answer_id: data.resting ? 91 : null,
                    },
                ]),
                count: 52,
            },
        }),
    );
    await page.goto(outages);
    await expect(group(page)).toHaveCount(0);
    for (const title of [station.title, panel.title]) {
        const record = card(page, title);
        await expect(
            record.getByRole("heading", { name: title }),
        ).toBeVisible();
        await expect(
            record.getByRole("button", { name: "Back in service" }),
        ).toHaveCount(1);
        await expect(record.getByText("Edit outage")).toBeVisible();
        await expect(record.getByText("Cancel this record")).toBeVisible();
        await expect(record.getByText("Production resumed")).toHaveCount(0);
    }
    await card(page, panel.title)
        .getByText("Still so", { exact: true })
        .click();
    await expect(
        page.getByRole("status").filter({
            hasText: "Panel repair: Saved.",
        }),
    ).toBeFocused();
    await expect(
        card(page, panel.title).getByRole("button", {
            name: "Still so",
            exact: true,
        }),
    ).toHaveCount(0);
    await expect(
        card(page, station.title).getByText("Still out", { exact: true }),
    ).toBeEnabled();
    await expect(
        card(page, panel.title).getByRole("button", {
            name: "Back in service",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        card(page, panel.title).getByText(/Confirmed as|ask again/),
    ).toHaveCount(0);
    await expect(
        card(page, station.title).getByRole("button", {
            name: "Back in service",
            exact: true,
        }),
    ).toHaveCount(1);
    await expect(
        card(page, station.title).getByText("Production resumed"),
    ).toHaveCount(0);
    expect(data.writes).toHaveLength(1);
    expect(data.writes[0]!.path).toContain("/outages/51/still-open/");
});

for (const [effect, open_loss_question] of [
    ["plant_stopped", null],
    ["unknown", null],
] as const) {
    test(
        "an active " +
            effect +
            " outage nobody is asked about keeps its end action",
        async ({ page }) => {
            await site(page);
            await page.route("**/plants/21/outages/", (r) =>
                r.fulfill({
                    json: {
                        ...paged([
                            {
                                ...panel,
                                effect,
                                available_dc_mw: null,
                                open_loss_question,
                            },
                        ]),
                    },
                }),
            );
            await page.goto(outages);
            await expect(
                card(page, panel.title).getByRole("button", {
                    name:
                        effect === "plant_stopped"
                            ? "Production resumed"
                            : "Back in service",
                    exact: true,
                }),
            ).toBeVisible();
            await expect(group(page)).toHaveCount(0);
        },
    );
}

for (const screen of ["forecast", "outages"] as const) {
    for (const result of [
        "success",
        "changed",
        "closed",
        "failure",
        403,
        404,
    ] as const) {
        test(`${screen} retries administrator Still so in place through ${result}`, async ({
            page,
        }) => {
            const data = await site(page, "admin");
            await page.goto(plantPath + "/" + screen + "/");
            const scope =
                screen === "forecast" ? group(page) : card(page, panel.title);
            const still = scope.getByRole("button", { name: "Still so" });
            await expect(still).toBeVisible();
            await page.route(
                "**/plants/21/outages/51/still-open/",
                (r) => r.abort("internetdisconnected"),
                { times: 1 },
            );
            await still.click();
            const guidance =
                "It is not known whether “Still so” was saved. Check before you send it again.";
            const error = scope
                .getByRole("alert")
                .filter({ hasText: guidance });
            await expect(error).toBeFocused();
            await expect(error).toHaveCount(1);
            const chart = page.getByRole("img", {
                name: "Hourly production (MWh)",
            });
            const top = () =>
                chart.evaluate((n) => n.getBoundingClientRect().top + scrollY);
            const before = screen === "forecast" ? await top() : null;
            const gate = Promise.withResolvers<void>();
            const started = Promise.withResolvers<void>();
            await page.route(
                "**/plants/21/outages/51/still-open/",
                async (r) => {
                    started.resolve();
                    await gate.promise;
                    if (result === "failure")
                        return r.abort("internetdisconnected");
                    if (result === "changed") {
                        data.response = "conflict";
                        return r.fallback();
                    }
                    if (result === "closed") {
                        data.closed = true;
                        return r.fallback();
                    }
                    if (typeof result === "number") {
                        data.failed = result;
                        return r.fulfill({
                            status: result,
                            json: {
                                code:
                                    result === 403
                                        ? "permission_denied"
                                        : "not_found",
                                message: "Refused",
                            },
                        });
                    }
                    return r.fallback();
                },
                { times: 1 },
            );
            try {
                await still.click();
                await started.promise;
                await expect(still).toBeDisabled();
                await expect(scope.getByRole("alert")).toHaveText(guidance);
                await expect(still).toHaveAccessibleDescription(guidance);
                if (before !== null) expect(await top()).toBe(before);
                else {
                    await expect(
                        page.getByRole("button", { name: "Report outage" }),
                    ).toBeDisabled();
                    await expect(
                        card(page, panel.title).getByText("Edit outage"),
                    ).toBeDisabled();
                    const cancel = card(page, panel.title).locator("summary");
                    await expect(cancel).toHaveCSS("cursor", "not-allowed");
                    await expect(cancel).toHaveCSS("opacity", "0.5");
                    await cancel.dispatchEvent("click");
                    await expect(
                        card(page, panel.title).locator("details[open]"),
                    ).toHaveCount(0);
                }
            } finally {
                gate.resolve();
            }
            if (result === "success")
                await expect(
                    page.getByRole("status").filter({
                        hasText: "Panel repair: Saved.",
                    }),
                ).toBeFocused();
            else if (result === "failure") {
                await expect(error).toBeFocused();
                await expect(still).toBeEnabled();
            } else if (typeof result === "number") {
                await expect(group(page)).toHaveCount(0);
                await expect(card(page, panel.title)).toHaveCount(0);
                if (screen === "outages")
                    await expect(
                        page.getByText(/Outage read failed/),
                    ).toBeVisible();
                else await expect(page.getByText(englishLine)).toBeVisible();
            } else if (result === "changed")
                await expect(
                    scope.getByRole("status").filter({
                        hasText:
                            "This record was changed meanwhile. Check it and answer again.",
                    }),
                ).toBeFocused();
            else
                await expect(
                    page.getByText(
                        "Panel repair: This record was already updated.",
                    ),
                ).toBeFocused();
            if (result !== "failure") await expect(error).toHaveCount(0);
        });
    }
}

test("ordinary outage refresh failures retain the list retry", async ({
    page,
}) => {
    const data = await site(page);
    await page.goto(outages);
    await expect(
        card(page, panel.title).getByRole("button", { name: "Still so" }),
    ).toBeVisible();
    data.failed = 500;
    await page.clock.setFixedTime(new Date("2026-12-14T12:10:00Z"));
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    const banner = page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(banner).toContainText("Outage read failed");
    data.failed = 0;
    await banner.getByText("Try again").click();
    await expect(banner).toHaveCount(0);
    await expect(
        card(page, panel.title).getByRole("button", { name: "Still so" }),
    ).toBeVisible();
});

for (const role of ["admin", "viewer"] as const) {
    for (const path of ["question", "editor"]) {
        test(`the ${role} return through the ${path} lands once on the second loss`, async ({
            page,
        }) => {
            const data = await site(page, role);
            const admin = role === "admin";
            let another = false;
            await page.route("**/plants/21/outages/", (route) =>
                route.fulfill({
                    json: {
                        ...paged([
                            {
                                ...station,
                                pending_request_id: another ? 8 : null,
                                pending_return_request_id: another ? 8 : null,
                            },
                            {
                                ...panel,
                                pending_request_id: data.pending ? 9 : null,
                                pending_return_request_id: data.pending
                                    ? 9
                                    : null,
                                ...(data.closed
                                    ? {
                                          revision: 2,
                                          status: "resolved",
                                          ends_at: "2026-12-13T21:00:00Z",
                                      }
                                    : {}),
                            },
                        ]),
                        can_propose: !admin,
                        proposal_unavailable_reason: null,
                    },
                }),
            );
            if (admin && path === "editor")
                await page.route("**/outages/51/", (route) => {
                    data.closed = true;
                    data.writes.push({
                        path: route.request().url(),
                        body: route.request().postDataJSON(),
                    });
                    return route.fulfill({
                        json: {
                            ...panel,
                            ...route.request().postDataJSON(),
                            revision: 2,
                            status: "resolved",
                        },
                    });
                });
            await page.goto(outages);
            const returnName = "Back in service";
            const stationReturn = card(page, station.title).getByRole(
                "button",
                {
                    name: returnName,
                    exact: true,
                },
            );
            const panelReturn = card(page, panel.title).getByRole("button", {
                name: returnName,
                exact: true,
            });
            await expect(stationReturn).toHaveCount(1);
            await expect(panelReturn).toHaveCount(1);
            if (path === "question") await panelReturn.click();
            else {
                await card(page, panel.title).getByText("Edit outage").click();
                await page
                    .getByLabel("Back in service on (optional)")
                    .fill("2026-12-14");
            }
            const gate = Promise.withResolvers<void>();
            const started = Promise.withResolvers<void>();
            await page.route("**/api/tenants/", async (r) => {
                started.resolve();
                await gate.promise;
                await r.fallback();
            });
            try {
                const send = admin ? "Save" : "Send for approval";
                await page
                    .getByRole("button", { name: send, exact: true })
                    .click();
                await started.promise;
                await expect(
                    page.getByText("This record was already updated."),
                ).toHaveCount(0);
                const report = page.getByRole("button", {
                    name: "Report outage",
                });
                if (path === "question") await expect(report).toBeDisabled();
                else await expect(report).toHaveCount(0);
                expect(data.writes).toHaveLength(1);
            } finally {
                gate.resolve();
            }
            const text = admin
                ? "Panel repair: Saved."
                : "Sent for approval. The forecast stays as it is until an administrator approves.";
            const receipt = (admin ? page : card(page, panel.title))
                .getByRole("status")
                .filter({ hasText: text });
            await expect(receipt).toBeFocused();
            await expect(page.locator("[data-live-region]")).toHaveText(text);
            await expect(
                page.locator("[data-screen-status]"),
            ).not.toContainText(text);
            await expect(
                page.getByText(cutoff.en, { exact: true }),
            ).toHaveCount(0);
            if (admin) {
                await expect(
                    card(page, station.title).getByText("Still out", {
                        exact: true,
                    }),
                ).toBeEnabled();
            } else {
                await expect(
                    card(page, station.title).getByRole("button", {
                        name: "Back in service",
                        exact: true,
                    }),
                ).toBeEnabled();
            }
            expect(data.writes).toHaveLength(1);
            if (!admin) {
                await expect(
                    card(page, panel.title).getByRole("link"),
                ).toHaveAttribute("href", "/app/w/1/inbox/?request=9");
                another = true;
                await page.reload();
                for (const [title, id] of [
                    [station.title, 8],
                    [panel.title, 9],
                ] as const) {
                    const row = card(page, title);
                    await expect(row.getByText(text)).toBeVisible();
                    await expect(row.getByText(text)).not.toBeFocused();
                    await expect(row.getByRole("link")).toHaveAttribute(
                        "href",
                        "/app/w/1/inbox/?request=" + id,
                    );
                }
                await expect(page.locator("[data-live-region]")).toBeEmpty();
            }
        });
    }
}

for (const status of ["pending", "approved", "rejected", "withdrawn"]) {
    test(
        "a replay with no matching return names the record for " + status,
        async ({ page }) => {
            const data = await site(page, "viewer");
            data.response = "lost";
            await page.goto(forecast);
            await group(page).getByText("Back in service").click();
            const send = group(page).getByText("Send for approval");
            await send.click();
            await expect(page.getByText("Outcome unknown")).toBeVisible();
            await page.route("**/change-requests/incidents/", (r) => {
                data.closed = true;
                expect(r.request().postDataJSON().idempotency_key).toBe(
                    data.writes[0]!.body.idempotency_key,
                );
                return r.fulfill({ json: { id: 9, status, kind: "incident" } });
            });
            await send.click();
            const receipt = page
                .getByRole("status")
                .filter({ hasText: "Panel repair:" });
            await expect(receipt).toBeFocused();
            await expect(receipt).toContainText(
                status === "pending"
                    ? "Sent for approval. The forecast stays as it is until an administrator approves."
                    : new RegExp("Status: " + status, "i"),
            );
            await expect(page.locator(".pending-approval")).toHaveCount(0);
        },
    );
}

for (const edit of ["title", "notes", "cancel"]) {
    test(
        "a pending " +
            edit +
            " change shows its approval link and blocks return on both screens",
        async ({ page }) => {
            const data = await site(page, "viewer");
            await page.route("**/plants/21/outages/**", (r) =>
                r.fulfill({
                    json: {
                        ...paged([
                            {
                                ...panel,
                                pending_request_id: data.pending ? 9 : null,
                                pending_return_request_id: null,
                            },
                        ]),
                        can_propose: true,
                        proposal_unavailable_reason: null,
                    },
                }),
            );
            await page.goto(outages);
            const record = card(page, panel.title);
            if (edit === "cancel") {
                await record.getByText("Cancel this record").click();
            } else {
                await record.getByText("Edit outage").click();
                await page
                    .getByLabel(
                        edit === "title"
                            ? "Title (optional)"
                            : "Notes (optional)",
                        {
                            exact: true,
                        },
                    )
                    .fill("Maintenance");
            }
            await page
                .getByRole("button", { name: "Send for approval", exact: true })
                .click();
            await expect(page.locator("[data-screen-status]")).toContainText(
                "Sent for approval. The forecast stays as it is until an administrator approves.",
            );
            expect(data.writes[0]!.body.action).toBe(
                edit === "cancel" ? "cancel" : "update",
            );
            for (const view of [outages, forecast]) {
                if (view === forecast) await page.goto(view);
                const target = view === outages ? record : panelLoss(page);
                await expect(target.getByRole("link")).toHaveAttribute(
                    "href",
                    "/app/w/1/inbox/?request=9",
                );
                await expect(page.locator(".pending-approval")).toHaveCount(1);
                await expect(page.getByText("Back in service")).toHaveCount(0);
                await expect(
                    page.getByRole("button", { name: "Still so" }),
                ).toHaveCount(0);
                if (view === outages)
                    await expect(record.getByText("Edit outage")).toHaveCount(
                        0,
                    );
            }
            expect(data.writes).toHaveLength(1);
        },
    );
}

for (const language of ["en", "tr"] as const) {
    test(
        "distinct waiting changes have one link per purpose in " + language,
        async ({ page }) => {
            await page.setViewportSize({ width: 390, height: 850 });
            await site(page, "viewer", language);
            const title = "Panel".repeat(24);
            let general = 10;
            await page.route("**/plants/21/outages/**", (r) =>
                r.fulfill({
                    json: {
                        ...paged([
                            {
                                ...panel,
                                title,
                                pending_request_id: general,
                                pending_return_request_id: 9,
                            },
                        ]),
                        can_propose: true,
                        proposal_unavailable_reason: null,
                    },
                }),
            );
            const en = language === "en";
            const visible = en
                ? "Waiting for approval · View"
                : "Onay bekliyor · Görüntüle";
            const returned = en ? "Return" : "Dönüş";
            const other = en ? "Other change" : "Diğer değişiklik";
            const record = card(page, title);
            for (const view of [outages, forecast, outages]) {
                await page.goto(view);
                const dual = view === outages && general !== 9;
                const container = view === outages ? record : loss(page, title);
                const returnLink = container.getByRole("link", {
                    name:
                        visible +
                        " (" +
                        (dual ? returned + " · " : "") +
                        title +
                        ")",
                    exact: true,
                });
                await expect(returnLink).toHaveText(visible);
                await expect(returnLink).toHaveAttribute(
                    "href",
                    "/app/w/1/inbox/?request=9",
                );
                await expect(container.getByRole("button")).toHaveCount(0);
                await expect(container).toContainText(
                    en
                        ? "Sent for approval. The forecast stays as it is until an administrator approves."
                        : "Onaya gönderildi. Yönetici onaylayana kadar tahmin değişmez.",
                );
                await expect(page.locator(".pending-approval")).toHaveCount(
                    dual ? 2 : 1,
                );
                if (dual) {
                    await expect(
                        record.getByText(returned, { exact: true }),
                    ).toBeVisible();
                    await expect(
                        record.getByText(other, { exact: true }),
                    ).toBeVisible();
                    const second = record.getByRole("link", {
                        name: visible + " (" + other + " · " + title + ")",
                        exact: true,
                    });
                    await expect(second).toHaveText(visible);
                    await expect(second).toHaveAttribute(
                        "href",
                        "/app/w/1/inbox/?request=10",
                    );
                }
                for (const target of await page
                    .locator(".pending-approval")
                    .all()) {
                    const bounds = await target.boundingBox();
                    expect(bounds!.height).toBeGreaterThanOrEqual(44);
                    expect(bounds!.width).toBeGreaterThanOrEqual(44);
                }
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth - innerWidth,
                    ),
                ).toBe(0);
                if (view === forecast) general = 9;
            }
        },
    );
}

test("the partial outage card shows one return button inside its question", async ({
    page,
}) => {
    await site(page);
    await page.goto(outages);
    const record = card(page, panel.title);
    await expect(record.getByText("Edit outage")).toBeVisible();
    await expect(record.getByText("Production resumed")).toHaveCount(0);
    await expect(
        record.getByRole("button", { name: "Back in service", exact: true }),
    ).toHaveCount(1);
});

test("a return in progress prevents opening a card cancellation", async ({
    page,
}) => {
    await site(page);
    await page.goto(outages);
    const record = card(page, panel.title);
    await record
        .getByRole("button", { name: "Back in service", exact: true })
        .click();
    const cancel = record.locator("summary");
    await expect(cancel).toHaveAttribute("aria-disabled", "true");
    await expect(cancel).toHaveCSS("cursor", "not-allowed");
    await expect(cancel).toHaveCSS("opacity", "0.5");
    await cancel.dispatchEvent("click");
    await expect(record.locator("details[open]")).toHaveCount(0);
    await expect(record.getByRole("button", { name: "Save" })).toBeEnabled();
});

test("a repeated editor save recognises the recorded return and new title", async ({
    page,
}) => {
    const data = await site(page);
    await page.route("**/outages/51/", (r) => {
        const body = r.request().postDataJSON();
        data.writes.push({ path: r.request().url(), body });
        if (!data.closed) {
            data.closed = true;
            return r.abort("failed");
        }
        return r.fulfill({
            status: 409,
            json: {
                code: "incident_revision_changed",
                message: "Changed",
                current: {
                    ...panel,
                    ...body,
                    revision: 2,
                    status: "resolved",
                    pending_return_request_id: null,
                },
            },
        });
    });
    await page.goto(outages);
    await card(page, panel.title).getByText("Edit outage").click();
    await page
        .getByLabel("Title (optional)", { exact: true })
        .fill("Panel service");
    await page.getByLabel("Back in service on (optional)").fill("2026-12-14");
    const save = page.getByRole("button", { name: "Save", exact: true });
    await save.click();
    await expect(page.getByText("Outcome unknown")).toBeVisible();
    await save.click();
    await expect(page.getByRole("region", { name: "Edit outage" })).toHaveCount(
        0,
    );
    await expect(
        page.getByRole("status").filter({ hasText: "Panel service: Saved." }),
    ).toBeFocused();
    await expect(page.getByText(cutoff.en, { exact: true })).toHaveCount(0);
    expect(data.writes.map((write) => write.body.expected_revision)).toEqual([
        1, 1,
    ]);
});

test("a failed refresh after proposing a return gives a titled receipt until the link is known", async ({
    page,
}) => {
    const data = await site(page, "viewer");
    await page.goto(outages);
    const row = card(page, panel.title);
    await row.getByText("Back in service").click();
    data.failed = 500;
    await row.getByText("Send for approval").click();
    const receipt = page.getByRole("status").filter({
        hasText:
            "Panel repair: Sent for approval. The forecast stays as it is until an administrator approves.",
    });
    await expect(receipt).toBeFocused();
    await expect(page.locator(".pending-approval")).toHaveCount(0);
    const banner = page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(banner).toContainText("Outage read failed");
    data.failed = 0;
    await banner.getByText("Try again").click();
    await expect(row.getByRole("link")).toHaveAttribute(
        "href",
        "/app/w/1/inbox/?request=9",
    );
    await expect(receipt).toHaveCount(0);
    await expect(
        row.getByText(
            "Sent for approval. The forecast stays as it is until an administrator approves.",
        ),
    ).not.toBeFocused();
    expect(data.writes).toHaveLength(1);
});

test("an administrator's Still so shows plain Turkish receipt and keeps focus if refresh fails", async ({
    page,
}) => {
    const trData = await site(page, "admin", "tr");
    await page.clock.setFixedTime(new Date("2026-12-28T12:00:00Z"));
    trData.nextAskOn = "2027-01-04";
    await page.goto(forecast);
    const trStill = panelLoss(page).getByRole("button", { name: "Hâlâ böyle" });
    await expect(trStill).toBeVisible();
    trData.failed = 500;
    await trStill.click();
    await expect(
        page.getByRole("status").filter({
            hasText: "Panel repair: Kaydedildi.",
        }),
    ).toBeFocused();
    expect(trData.writes).toHaveLength(1);
    expect(trData.writes[0]!.path).toContain("/outages/51/still-open/");
});

test("an administrator's Still so handles 409 conflict, 400 closed and unconfirmed writes cleanly", async ({
    page,
}) => {
    const data = await site(page, "admin", "en");
    await page.goto(outages);
    const record = card(page, panel.title);
    data.response = "conflict";
    await record.getByRole("button", { name: "Still so" }).click();
    await expect(
        record.getByRole("status").filter({
            hasText:
                "This record was changed meanwhile. Check it and answer again.",
        }),
    ).toBeFocused();
    await expect(
        page.getByText("Panel repair: This record was already updated."),
    ).toHaveCount(0);

    data.response = "lost";
    await record.getByRole("button", { name: "Still so" }).click();
    await expect(
        record.getByRole("alert").filter({
            hasText:
                "It is not known whether “Still so” was saved. Check before you send it again.",
        }),
    ).toBeFocused();
    await expect(
        page.getByRole("button", { name: "Report outage" }),
    ).toBeEnabled();

    data.closed = true;
    await record.getByRole("button", { name: "Still so" }).click();
    await expect(
        page.getByRole("status").filter({
            hasText: "Panel repair: This record was already updated.",
        }),
    ).toBeFocused();
    await expect(record.getByRole("button", { name: "Still so" })).toHaveCount(
        0,
    );
});

test("a viewer's pending return stays visible while resting", async ({
    page,
}) => {
    const viewerData = await site(page, "viewer", "en");
    await page.goto(forecast);
    await expect(
        panelLoss(page).getByRole("button", { name: "Still so" }),
    ).toHaveCount(0);
    await expect(
        panelLoss(page).getByRole("button", { name: "Back in service" }),
    ).toBeVisible();
    viewerData.resting = true;
    viewerData.pending = true;
    await page.reload();
    await expect(panelLoss(page).getByRole("link")).toHaveAttribute(
        "href",
        "/app/w/1/inbox/?request=9",
    );
});

for (const [language, role] of [
    ["tr", "admin"],
    ["en", "viewer"],
] as const)
    test(`a station that failed today is reported back from tomorrow by the ${role}`, async ({
        page,
    }) => {
        const en = language === "en";
        await page.setViewportSize({ width: 390, height: 844 });
        const data = await site(page, role, language);
        data.today = true;
        await page.goto(outages);
        const record = card(page, panel.title);
        await record
            .getByRole("button", {
                name: en ? "Back in service" : "Yeniden devrede",
                exact: true,
            })
            .click();
        await expect(
            record.getByText(
                en
                    ? "It was out today, so it counts as in service from tomorrow."
                    : "Bugün devre dışı kaldığı için yarından itibaren devrede sayılır.",
            ),
        ).toBeVisible();
        await expect(record.getByRole("radio")).toHaveCount(0);
        await expect(record.getByRole("checkbox")).toHaveCount(en ? 0 : 2);
        await expect(
            record.getByText("If only some are back, tell your administrator."),
        ).toHaveCount(en ? 1 : 0);
        expect(await accessibilityViolations(page)).toEqual([]);
        await record
            .getByRole("button", {
                name: en ? "Send for approval" : "Kaydet",
                exact: true,
            })
            .click();
        await expect.poll(() => data.writes.length).toBe(1);
        const { body } = data.writes[0]!;
        expect(Date.parse(String(body.ends_at))).toBe(
            Date.parse("2026-12-14T21:00:00Z"),
        );
        expect(body).not.toHaveProperty("stations_back");
    });

for (const screen of ["forecast", "outages"] as const)
    test(`some of a record's stations are reported back on ${screen}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const data = await site(page, "admin", "en");
        await page.route("**/plants/21/outages/**", (route) =>
            route.request().method() === "GET"
                ? route.fulfill({
                      json: {
                          ...paged([
                              {
                                  ...panel,
                                  effect: "stations_out",
                                  stations_out: [3, 4, 9, 10, 17],
                                  available_dc_mw: null,
                                  // At rest, the card offers the return by its own form.
                                  open_loss_question:
                                      screen === "forecast" ? "still_so" : null,
                              },
                          ]),
                          can_propose: false,
                          proposal_unavailable_reason: null,
                      },
                  })
                : route.fallback(),
        );
        await page.goto(`${plantPath}/${screen}/`);
        const loss =
            screen === "forecast" ? group(page) : card(page, panel.title);
        await loss
            .getByRole("button", { name: "Back in service", exact: true })
            .click();
        const stations = loss.getByRole("checkbox");
        await expect(stations).toHaveCount(5);
        const save = loss.getByRole("button", { name: "Save", exact: true });
        for (const station of await stations.all()) await station.uncheck();
        await save.click();
        await expect(loss.getByRole("alert")).toContainText(
            "Choose the stations that are back in service.",
        );
        for (const number of [3, 4])
            await loss
                .getByRole("checkbox", {
                    name: `Station ${number}`,
                    exact: true,
                })
                .check();
        await loss
            .getByRole("radio", { name: "Tomorrow", exact: true })
            .check();
        expect(await accessibilityViolations(page)).toEqual([]);
        await save.click();
        await expect.poll(() => data.writes.length).toBe(1);
        expect(data.writes[0]).toEqual({
            path: "/api/tenants/1/regions/11/plants/21/outages/51/resolve/",
            body: {
                expected_revision: 1,
                ends_at: "2026-12-14T21:00:00.000Z",
                stations_back: [3, 4],
            },
        });
    });

test("a partial return that meets another one keeps its own stations", async ({
    page,
}) => {
    const data = await site(page, "admin", "en");
    let record = {
        ...panel,
        effect: "stations_out",
        stations_out: [3, 4, 9],
        available_dc_mw: null as number | null,
        open_loss_question: null,
    };
    await page.route("**/plants/21/outages/**", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  json: {
                      ...paged([record]),
                      can_propose: false,
                      proposal_unavailable_reason: null,
                  },
              })
            : route.fallback(),
    );
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/outages/51/resolve/", (route) => {
        bodies.push(route.request().postDataJSON());
        if (bodies.length > 1) return route.fallback();
        record = { ...record, revision: 2, stations_out: [4, 9] };
        return route.fulfill({
            status: 409,
            json: {
                code: "incident_revision_changed",
                message: "Changed",
                current: record,
            },
        });
    });
    await page.goto(outages);
    const loss = card(page, panel.title);
    await loss
        .getByRole("button", { name: "Back in service", exact: true })
        .click();
    const station = (number: number) =>
        loss.getByRole("checkbox", { name: `Station ${number}`, exact: true });
    await station(3).uncheck();
    await station(9).uncheck();
    const save = loss.getByRole("button", { name: "Save", exact: true });
    await save.click();
    await expect(station(3)).toHaveCount(0);
    await expect(station(4)).toBeChecked();
    await expect(station(9)).not.toBeChecked();
    await save.click();
    await expect.poll(() => data.writes.length).toBe(1);
    expect(bodies.map((body) => body.stations_back)).toEqual([[4], [4]]);
    expect(bodies[1]!.expected_revision).toBe(2);
});

test("tomorrow is counted from the day a return is sent", async ({ page }) => {
    const data = await site(page, "admin", "en");
    data.resting = true;
    await page.clock.setFixedTime(new Date("2026-12-14T20:59:00Z"));
    await page.goto(outages);
    const loss = card(page, panel.title);
    await loss
        .getByRole("button", { name: "Back in service", exact: true })
        .click();
    await loss.getByRole("radio", { name: "Tomorrow", exact: true }).check();
    await page.clock.setFixedTime(new Date("2026-12-14T21:01:00Z"));
    await loss.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => data.writes.length).toBe(1);
    expect(data.writes[0]!.body.ends_at).toBe("2026-12-15T21:00:00.000Z");
});

for (const screen of ["forecast", "outages"] as const) {
    test(`a return form on ${screen} keeps its date and retry key when the loss goes to rest`, async ({
        page,
    }) => {
        const data = await site(page, "viewer", "en");
        await page.goto(plantPath + "/" + screen + "/");
        const row =
            screen === "forecast" ? panelLoss(page) : card(page, panel.title);
        await row
            .getByRole("button", { name: "Back in service", exact: true })
            .click();
        await row
            .getByRole("radio", { name: "An earlier day", exact: true })
            .check();
        const dayInput = row.getByLabel("Back in service on", {
            exact: true,
        });
        await expect(row.getByLabel(/Reason/)).toHaveCount(0);
        await dayInput.fill("2026-12-10");
        data.response = "lost";
        await row
            .getByRole("button", { name: "Send for approval", exact: true })
            .click();
        await expect(row.getByText(/Outcome unknown/)).toBeVisible();

        data.resting = true;
        await page.clock.setFixedTime(new Date("2026-12-14T12:10:00Z"));
        await page.evaluate(() =>
            document.dispatchEvent(
                new Event("visibilitychange", { bubbles: true }),
            ),
        );
        await expect(row.getByText(/Still so\?/)).toHaveCount(0);
        await expect(dayInput).toHaveValue("2026-12-10");

        await row
            .getByRole("button", { name: "Send for approval", exact: true })
            .click();
        await expect(row.getByRole("link")).toHaveAttribute(
            "href",
            "/app/w/1/inbox/?request=9",
        );
        expect(data.writes).toHaveLength(2);
        expect(data.writes[1]!.body.idempotency_key).toBe(
            data.writes[0]!.body.idempotency_key,
        );
    });

    test(`an uncertain Still so save followed by a failed GET keeps warning and retry on ${screen}`, async ({
        page,
    }) => {
        const data = await site(page, "admin", "en");
        await page.goto(plantPath + "/" + screen + "/");
        const row =
            screen === "forecast" ? panelLoss(page) : card(page, panel.title);
        const still = row.getByRole("button", {
            name: "Still so",
            exact: true,
        });
        await expect(still).toBeVisible();

        data.response = "lost";
        data.failed = 500;
        const failedGet = page.waitForResponse(
            (r) =>
                r.url().includes("/plants/21/outages/") &&
                r.request().method() === "GET" &&
                r.status() === 500,
        );
        await still.click();
        await failedGet;
        const warning = row.getByRole("alert").filter({
            hasText:
                "It is not known whether “Still so” was saved. Check before you send it again.",
        });
        await expect(warning).toBeVisible();
        await expect(warning).toBeFocused();
        await expect(still).toBeEnabled();
        if (screen === "outages") {
            const refreshBanner = page
                .getByRole("alert")
                .filter({ hasText: "Could not refresh" });
            await expect(refreshBanner).toBeVisible();
        }

        data.failed = 0;
        await still.click();
        await expect(
            page.getByRole("status").filter({
                hasText: "Panel repair: Saved.",
            }),
        ).toBeFocused();
    });
}

test("an administrator receipt survives metadata edits and failed refreshes and clears on capacity correction or closure", async ({
    page,
}) => {
    const data = await site(page, "admin", "en");
    let revision = 1;
    let title = panel.title;
    let available = 122;
    let answerId: number | null = null;
    await page.route("**/plants/21/outages/**", async (route) => {
        if (route.request().method() !== "GET") return route.fallback();
        if (data.failed)
            return route.fulfill({
                status: data.failed,
                json: { message: "Outage read failed", code: "server_error" },
            });
        const scoped =
            new URL(route.request().url()).searchParams.get("scope") ===
            "open_loss";
        const row = {
            ...panel,
            revision,
            title,
            available_dc_mw: available,
            open_loss_question:
                data.closed || data.resting ? null : ("still_so" as const),
            open_loss_next_ask_on:
                !data.closed && data.resting ? data.nextAskOn : null,
            open_loss_answer_id: !data.closed ? answerId : null,
            ...(data.closed
                ? {
                      status: "resolved",
                      ends_at: "2026-12-13T21:00:00Z",
                  }
                : {}),
        };
        return route.fulfill({
            json: {
                ...paged(data.closed && scoped ? [] : [row]),
                can_propose: false,
                proposal_unavailable_reason: null,
            },
        });
    });

    await page.goto(forecast);
    answerId = 91;
    await panelLoss(page)
        .getByRole("button", { name: "Still so", exact: true })
        .click();
    const receipt = page.getByRole("status").filter({
        hasText: "Panel repair: Saved.",
    });
    await expect(receipt).toBeFocused();

    // Title-only edit keeping the hold keeps the receipt.
    revision = 2;
    title = "Panel repair updated";
    await page.clock.setFixedTime(new Date("2026-12-14T12:05:00Z"));
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(receipt).toBeVisible();

    // Failed refresh keeps the receipt.
    data.failed = 500;
    await page.clock.setFixedTime(new Date("2026-12-14T12:10:00Z"));
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(receipt).toBeVisible();

    // Capacity correction breaks the hold -> receipt disappears and question returns.
    data.failed = 0;
    revision = 3;
    available = 118;
    data.resting = false;
    answerId = null;
    await page.clock.setFixedTime(new Date("2026-12-14T12:15:00Z"));
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(receipt).toHaveCount(0);
    await expect(
        group(page).getByText(
            "Panel capacity in service is recorded as 118 MWp since 7 Dec 2026. Still so?",
            { exact: true },
        ),
    ).toBeVisible();

    // Confirm again, then close the outage -> receipt disappears.
    answerId = 92;
    await page.route(
        /\/plants\/21\/outages\/51\/still-open\/$/,
        (route) => {
            data.resting = true;
            return route.fulfill({
                status: 200,
                json: {
                    ...panel,
                    revision,
                    title,
                    available_dc_mw: available,
                    open_loss_question: null,
                    open_loss_next_ask_on: data.nextAskOn,
                    open_loss_answer_id: 92,
                },
            });
        },
        { times: 1 },
    );
    await group(page)
        .getByRole("button", { name: "Still so", exact: true })
        .click();
    const secondReceipt = page.getByRole("status").filter({
        hasText: "Panel repair updated: Saved.",
    });
    await expect(secondReceipt).toBeFocused();

    data.closed = true;
    revision = 4;
    await page.clock.setFixedTime(new Date("2026-12-14T12:20:00Z"));
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(secondReceipt).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    test(`a read-only support visit shows one refusal on the editing switch in ${language}`, async ({
        page,
    }) => {
        const en = language === "en";
        const data = await site(page, "observing", language);
        await page.goto(forecast);
        const region = group(page, en ? question : "Devam eden kesintiler");
        const still = region.getByRole("button", {
            name: en ? "Still so" : "Hâlâ böyle",
            exact: true,
        });
        await still.click();
        const refusalText = en
            ? "Editing is off. Turn it on, then try again."
            : "Düzenleme kapalı. Açıp yeniden deneyin.";
        const stripAlert = page
            .locator(".support-strip-message")
            .filter({ hasText: refusalText });
        await expect(stripAlert).toBeVisible();
        await expect(page.getByText(refusalText, { exact: true })).toHaveCount(
            1,
        );
        await expect(region.getByRole("alert")).toHaveCount(0);
        await expect(
            page.getByRole("switch", {
                name: en ? "Editing" : "Düzenleme",
                exact: true,
            }),
        ).toBeFocused();
        await expect(still).toBeVisible();
        await expect(still).toBeEnabled();
        expect(data.writes).toHaveLength(1);
        expect(data.resting).toBe(false);
    });

    test(`a Still so conflict sits inside its loss card without repeating the title in ${language}`, async ({
        page,
    }) => {
        const en = language === "en";
        const data = await site(page, "admin", language);
        await page.goto(forecast);
        data.response = "conflict";
        const row = panelLoss(page);
        await row
            .getByRole("button", {
                name: en ? "Still so" : "Hâlâ böyle",
                exact: true,
            })
            .click();
        const noticeText = en
            ? "This record was changed meanwhile. Check it and answer again."
            : "Bu kayıt bu arada değişti. Kontrol edip yeniden yanıtlayın.";
        const notice = row.getByRole("status").filter({ hasText: noticeText });
        await expect(notice).toBeVisible();
        await expect(notice).toBeFocused();
        expect(await notice.textContent()).toBe(noticeText);
    });
}

for (const [language, width, role] of [
    ["en", 390, "admin"],
    ["tr", 390, "viewer"],
    ["en", 1280, "viewer"],
    ["tr", 1280, "admin"],
] as const) {
    test(`expected return day question, prefilled return and Not yet flow in ${language} at ${width}px for ${role}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 850 });
        const en = language === "en";
        const admin = role === "admin";
        const data = await site(page, role, language);
        data.question = "expected_return";
        data.expectedReturnOn = "2026-12-16";
        data.nextAskOn = "2026-12-23";
        await page.clock.setFixedTime(new Date("2026-12-16T09:00:00Z"));

        await page.goto(forecast);
        const region = group(page, en ? question : "Devam eden kesintiler");
        const state = en
            ? "Panel capacity in service is recorded as 122 MWp since 7 Dec 2026. 16 Dec 2026 was given as the expected return."
            : "7 Aralık 2026 tarihinden beri devredeki panel gücü 122 MWp olarak kayıtlı. 16 Aralık 2026 dönüş günü olarak girilmişti.";
        const asked = en ? "Is it back in service?" : "Yeniden devrede mi?";
        const prompt = region.getByText(admin ? `${state} ${asked}` : state, {
            exact: true,
        });
        await expect(prompt).toBeVisible();
        const promptText = await prompt.textContent();
        expect(promptText).toContain(
            en ? "7\u00a0Dec\u00a02026" : "7\u00a0Aralık\u00a02026",
        );
        expect(promptText).toContain(
            en ? "16\u00a0Dec\u00a02026" : "16\u00a0Aralık\u00a02026",
        );

        const notYet = region.getByRole("button", {
            name: en ? "Not yet" : "Henüz değil",
            exact: true,
        });
        const back = region.getByRole("button", {
            name: en ? "Back in service" : "Yeniden devrede",
            exact: true,
        });
        if (admin) await expect(notYet).toBeVisible();
        else await expect(notYet).toHaveCount(0);
        await expect(back).toBeVisible();
        expect(
            await page.evaluate(
                () =>
                    document.documentElement.scrollWidth -
                    document.documentElement.clientWidth,
            ),
        ).toBe(0);
        expect(
            await region
                .locator("button,input,textarea")
                .evaluateAll((nodes) =>
                    nodes.every((n) => n.getBoundingClientRect().height >= 44),
                ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        // Opening return prefills the expected day (even two days later) without auto-submitting.
        await page.clock.setFixedTime(new Date("2026-12-18T09:00:00Z"));
        await back.click();
        const dayInput = region.getByLabel(
            en ? "Back in service on" : "Devreye girdiği gün",
        );
        await expect(
            region.getByRole("radio", { name: en ? "Today" : "Bugün" }),
        ).toBeFocused();
        await expect(dayInput).toHaveValue("2026-12-16");
        await expect(dayInput).toHaveAttribute("min", "2026-12-08");
        await expect(dayInput).toHaveAttribute("max", "2026-12-17");
        await dayInput.fill("2026-12-17");
        await expect(dayInput).toHaveValue("2026-12-17");
        expect(data.writes).toEqual([]);
        await region
            .getByRole("button", { name: en ? "Close" : "Vazgeç", exact: true })
            .click();
        await expect(back).toBeFocused();
        await page.clock.setFixedTime(new Date("2026-12-16T09:00:00Z"));

        if (admin) {
            await notYet.click();
            const receiptText = en
                ? "Panel repair: Saved."
                : "Panel repair: Kaydedildi.";
            await expect(
                page.getByRole("status").filter({ hasText: receiptText }),
            ).toBeFocused();
            await expect(notYet).toHaveCount(0);
            await expect(back).toBeVisible();
            await expect(
                region.getByText(
                    en
                        ? /Is it back|expected return/
                        : /Yeniden devrede mi|dönüş günü/,
                ),
            ).toHaveCount(0);
            expect(data.writes).toEqual([
                {
                    path: "/api/tenants/1/regions/11/plants/21/outages/51/still-open/",
                    body: {
                        expected_revision: 1,
                        question: "expected_return",
                        previous_answer_id: null,
                    },
                },
            ]);
            expect(await accessibilityViolations(page)).toEqual([]);

            // On Outages: editor opens with blank expected_return_on; entering a new expected day
            // keeps the loss resting (does not re-ask Still so?) and shows the expected return day.
            const putBodies: Record<string, unknown>[] = [];
            await page.route("**/plants/21/outages/51/", async (route) => {
                if (route.request().method() !== "PUT") return route.fallback();
                const body = route.request().postDataJSON();
                putBodies.push(body);
                data.expectedReturnOn = body.expected_return_on;
                data.nextAskOn = body.expected_return_on;
                data.resting = true;
                return route.fulfill({
                    status: 200,
                    json: {
                        ...panel,
                        revision: 2,
                        expected_return_on: data.expectedReturnOn,
                        open_loss_question: null,
                        open_loss_next_ask_on: data.nextAskOn,
                        open_loss_answer_id: data.answerId,
                    },
                });
            });
            await page.goto(plantPath + "/outages/");
            const record = card(page, panel.title);
            const editButton = record.getByRole("button", {
                name: en ? "Edit outage" : "Kesintiyi düzenle",
                exact: true,
            });
            await expect(record).toBeVisible();
            await expect(editButton).toBeVisible();
            await expect(region).toHaveCount(0);
            await expect(
                record.getByText(
                    en ? /^Expected return:/ : /^Beklenen dönüş günü:/,
                ),
            ).toHaveCount(0);
            await editButton.click();
            const editor = page.getByRole("region", {
                name: en ? "Edit outage" : "Kesintiyi düzenle",
            });
            const expectedInput = editor.getByLabel(
                en
                    ? "Expected return (optional)"
                    : "Beklenen dönüş günü (isteğe bağlı)",
                { exact: true },
            );
            await expect(expectedInput).toHaveValue("");
            await expectedInput.fill("2026-12-20");
            await editor
                .getByRole("button", {
                    name: en ? "Save" : "Kaydet",
                    exact: true,
                })
                .click();
            await expect(editor).toHaveCount(0);
            expect(putBodies).toHaveLength(1);
            expect(putBodies[0]!.expected_return_on).toBe("2026-12-20");
            await expect(region).toHaveCount(0);
            await expect(
                record.getByText(
                    en
                        ? "Expected return: 20 Dec 2026"
                        : "Beklenen dönüş günü: 20 Aralık 2026",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(
                record.getByText(
                    en
                        ? /Confirmed as|ask again/
                        : /Sürdüğü onaylandı|soracağız/,
                ),
            ).toHaveCount(0);
        } else {
            await expect(notYet).toHaveCount(0);
            await expect(back).toBeVisible();
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    });
}

for (const language of ["en", "tr"] as const) {
    test(`a failed Not yet network click names the button in ${language}`, async ({
        page,
    }) => {
        const en = language === "en";
        const data = await site(page, "admin", language);
        data.question = "expected_return";
        data.expectedReturnOn = "2026-12-16";
        await page.clock.setFixedTime(new Date("2026-12-16T09:00:00Z"));

        await page.goto(forecast);
        const region = group(page, en ? question : "Devam eden kesintiler");
        const notYet = region.getByRole("button", {
            name: en ? "Not yet" : "Henüz değil",
            exact: true,
        });
        await expect(notYet).toBeVisible();
        await page.route(
            "**/plants/21/outages/51/still-open/",
            (route) => route.abort("internetdisconnected"),
            { times: 1 },
        );
        await notYet.click();
        const alertText = en
            ? "It is not known whether “Not yet” was saved. Check before you send it again."
            : "“Henüz değil” yanıtının kaydedilip kaydedilmediği bilinmiyor. Yeniden göndermeden önce kontrol edin.";
        await expect(
            region.getByRole("alert").filter({ hasText: alertText }),
        ).toBeFocused();
    });

    test(`an administrator's lost Not yet followed by a failed GET names the action in ${language}`, async ({
        page,
    }) => {
        const en = language === "en";
        const data = await site(page, "admin", language);
        data.question = "expected_return";
        data.expectedReturnOn = "2026-12-16";
        data.nextAskOn = "2026-12-23";
        await page.clock.setFixedTime(new Date("2026-12-16T09:00:00Z"));

        await page.goto(forecast);
        const row = panelLoss(page);
        const notYet = row.getByRole("button", {
            name: en ? "Not yet" : "Henüz değil",
            exact: true,
        });
        await expect(notYet).toBeVisible();

        data.response = "lost";
        data.failed = 500;
        const failedGet = page.waitForResponse(
            (r) =>
                r.url().includes("/plants/21/outages/") &&
                r.request().method() === "GET" &&
                r.status() === 500,
        );
        await notYet.click();
        await failedGet;
        const warningText = en
            ? "It is not known whether “Not yet” was saved. Check before you send it again."
            : "“Henüz değil” yanıtının kaydedilip kaydedilmediği bilinmiyor. Yeniden göndermeden önce kontrol edin.";
        const warning = row.getByRole("alert").filter({ hasText: warningText });
        await expect(warning).toBeVisible();
        await expect(warning).toBeFocused();
        await expect(notYet).toBeEnabled();

        data.failed = 0;
        await notYet.click();
        const receiptText = en
            ? "Panel repair: Saved."
            : "Panel repair: Kaydedildi.";
        await expect(
            page.getByRole("status").filter({ hasText: receiptText }),
        ).toBeFocused();
    });

    test(`expected return day questions name stations (singular and plural) and kWp capacity in ${language}`, async ({
        page,
    }) => {
        const en = language === "en";
        const data = await site(page, "admin", language, true);
        data.question = "expected_return";
        data.expectedReturnOn = "2026-12-16";
        await page.clock.setFixedTime(new Date("2026-12-16T09:00:00Z"));

        // Panel capacity scaled to kWp on Forecast.
        await page.goto(forecast);
        const region = group(page, en ? question : "Devam eden kesintiler");
        const kwpPrompt = region.getByText(
            en
                ? "Panel capacity in service is recorded as 450.5 kWp since 7 Dec 2026. 16 Dec 2026 was given as the expected return. Is it back in service?"
                : "7 Aralık 2026 tarihinden beri devredeki panel gücü 450,5 kWp olarak kayıtlı. 16 Aralık 2026 dönüş günü olarak girilmişti. Yeniden devrede mi?",
            { exact: true },
        );
        await expect(kwpPrompt).toBeVisible();

        // Singular and plural stations out on Forecast (full state sentence) and Outages (short inline question).
        await page.route("**/plants/21/outages/**", async (route) => {
            if (route.request().method() !== "GET") return route.fallback();
            const rows = [
                {
                    ...panel,
                    id: 61,
                    title: "Station 4 fault",
                    effect: "stations_out",
                    starts_at: "2026-11-30T21:00:00Z",
                    available_dc_mw: null,
                    stations_out: [4],
                    expected_return_on: "2026-12-16",
                    open_loss_question: "expected_return" as const,
                },
                {
                    ...panel,
                    id: 62,
                    title: "Stations 4 and 10 fault",
                    effect: "stations_out",
                    starts_at: "2026-11-30T21:00:00Z",
                    available_dc_mw: null,
                    stations_out: [4, 10],
                    expected_return_on: "2026-12-16",
                    open_loss_question: "expected_return" as const,
                },
            ];
            return route.fulfill({
                json: {
                    ...paged(rows),
                    can_propose: false,
                    proposal_unavailable_reason: null,
                    morning_update: "08:40",
                },
            });
        });
        await page.goto(forecast);
        const single = loss(page, "Station 4 fault").getByText(
            en
                ? "Inverter station 4 out since 1 Dec 2026. 16 Dec 2026 was given as the expected return. Is it back in service?"
                : "4 numaralı inverter istasyonu, 1 Aralık 2026 tarihinden beri devre dışı. 16 Aralık 2026 dönüş günü olarak girilmişti. Yeniden devrede mi?",
            { exact: true },
        );
        const plural = loss(page, "Stations 4 and 10 fault").getByText(
            en
                ? "Inverter stations 4, 10 out since 1 Dec 2026. 16 Dec 2026 was given as the expected return. Is it back in service?"
                : "4, 10 numaralı inverter istasyonları, 1 Aralık 2026 tarihinden beri devre dışı. 16 Aralık 2026 dönüş günü olarak girilmişti. Yeniden devrede mi?",
            { exact: true },
        );
        await expect(single).toBeVisible();
        await expect(plural).toBeVisible();
        expect(await single.textContent()).toContain(
            en ? "1\u00a0Dec\u00a02026" : "1\u00a0Aralık\u00a02026",
        );
        expect(await plural.textContent()).toContain(
            en ? "16\u00a0Dec\u00a02026" : "16\u00a0Aralık\u00a02026",
        );

        await page.goto(plantPath + "/outages/");
        const shortExpected = en
            ? "Is it back in service?"
            : "Yeniden devrede mi?";
        await expect(
            card(page, "Station 4 fault").getByText(shortExpected, {
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            card(page, "Stations 4 and 10 fault").getByText(shortExpected, {
                exact: true,
            }),
        ).toBeVisible();
    });
}

test("Outages aligns card question and resting action for unanswered and resting losses with a future expected day", async ({
    page,
}) => {
    const data = await site(page, "admin", "en");
    data.expectedReturnOn = "2026-12-20";
    data.question = "still_so";
    data.resting = false;

    await page.goto(plantPath + "/outages/");
    const region = group(page);
    const record = card(page, panel.title);
    await expect(record).toBeVisible();
    await expect(region).toHaveCount(0);
    await expect(
        record.getByRole("button", { name: "Edit outage", exact: true }),
    ).toBeVisible();
    await expect(record.getByText("Still so?", { exact: true })).toBeVisible();
    await expect(
        record.getByText("Expected return: 20 Dec 2026", { exact: true }),
    ).toBeVisible();
    await expect(
        record.getByRole("button", { name: "Back in service", exact: true }),
    ).toHaveCount(1);
    await expect(record.getByText(/Confirmed as|ask again/)).toHaveCount(0);

    // Switch to resting with the same future expected day -> card question leaves,
    // card keeps Back in service beside Expected return and shows no resting line.
    data.resting = true;
    data.nextAskOn = "2026-12-20";
    await page.reload();
    await expect(record).toBeVisible();
    await expect(
        record.getByRole("button", { name: "Back in service", exact: true }),
    ).toHaveCount(1);
    await expect(
        record.getByText("Expected return: 20 Dec 2026", { exact: true }),
    ).toBeVisible();
    await expect(record.getByText(/Still so\?/)).toHaveCount(0);
    await expect(record.getByText(/Confirmed as|ask again/)).toHaveCount(0);
    await expect(region).toHaveCount(0);
});

test("outages tab keeps the open-loss question inside its card without a separate section or next-ask date", async ({
    page,
}) => {
    await site(page, "admin", "en");
    await page.goto(plantPath + "/outages/");
    const record = card(page, panel.title);
    await expect(record).toBeVisible();
    await expect(group(page)).toHaveCount(0);
    await expect(
        record.getByText("Panel capacity in service: 122\u00a0MWp", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(record.getByText("Still so?", { exact: true })).toBeVisible();
    await expect(
        record.getByText(/Panel capacity in service is recorded as/),
    ).toHaveCount(0);
    await record.getByRole("button", { name: "Still so", exact: true }).click();
    await expect(
        page.getByRole("status").filter({
            hasText: "Panel repair: Saved.",
        }),
    ).toBeFocused();
    await expect(record.getByText(/ask again/i)).toHaveCount(0);
});

const stopTexts = {
    en: {
        list: "Ongoing outages",
        full: "The plant is recorded as stopped since 13 Dec 2026, 10:00. Has production resumed?",
        short: "Has production resumed?",
        still: "Still stopped",
        resumed: "Production resumed",
        time: "Day and time production resumed",
        save: "Save",
        early: "Choose an end after the start.",
        confirmed: "Transformer fault: Saved.",
    },
    tr: {
        list: "Devam eden kesintiler",
        full: "Kayıtlara göre santral 13 Aralık 2026, 10:00 itibarıyla duruyor. Üretim yeniden başladı mı?",
        short: "Üretim yeniden başladı mı?",
        still: "Hâlâ duruyor",
        resumed: "Üretim başladı",
        time: "Üretimin başladığı gün ve saat",
        save: "Kaydet",
        early: "Başlangıçtan sonraki bir bitiş saati seçin.",
        confirmed: "Transformer fault: Kaydedildi.",
    },
};
for (const language of ["en", "tr"] as const) {
    for (const width of [390, 1280]) {
        const text = stopTexts[language];

        test(`Forecast asks with the day and hour whether an open stop still stands in ${language} at ${width}px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 900 });
            const data = await site(page, "admin", language);
            data.fullStop = true;
            await page.goto(forecast);
            const asked = group(page, text.list);
            await expect(
                asked.getByText(text.full, { exact: true }),
            ).toBeVisible();
            expect(await accessibilityViolations(page)).toEqual([]);
            await asked
                .getByRole("button", { name: text.still, exact: true })
                .click();
            await expect(
                page.getByRole("status").filter({ hasText: text.confirmed }),
            ).toBeFocused();
            expect(data.writes).toEqual([
                {
                    path: expect.stringContaining("/outages/51/still-open/"),
                    body: {
                        expected_revision: 1,
                        question: "still_so",
                        previous_answer_id: null,
                    },
                },
            ]);
        });

        test(`Outages takes the hour production resumed in ${language} at ${width}px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 900 });
            const data = await site(page, "admin", language);
            data.fullStop = true;
            await page.goto(outages);
            const stop = card(page, stopped.title);
            await expect(
                stop.getByText(text.short, { exact: true }),
            ).toBeVisible();
            await stop
                .getByRole("button", { name: text.resumed, exact: true })
                .click();
            const time = stop.getByLabel(text.time, { exact: true });
            await expect(time).toBeFocused();
            await expect(time).toHaveValue("2026-12-14T15:00");
            await time.fill("2026-12-13T10:00");
            const save = stop.getByRole("button", {
                name: text.save,
                exact: true,
            });
            await save.click();
            await expect(stop.getByText(text.early)).toBeVisible();
            expect(data.writes).toHaveLength(0);
            expect(await accessibilityViolations(page)).toEqual([]);
            await time.fill("2026-12-14T09:30");
            await save.click();
            await expect.poll(() => data.writes).toHaveLength(1);
            expect(data.writes[0]).toMatchObject({
                path: expect.stringContaining("/outages/51/resolve/"),
                body: {
                    expected_revision: 1,
                    ends_at: "2026-12-14T06:30:00.000Z",
                },
            });
            await expect(
                stop.getByRole("button", { name: text.still, exact: true }),
            ).toHaveCount(0);
        });
    }
}

for (const [language, role] of [
    ["tr", "admin"],
    ["en", "viewer"],
] as const)
    test(`a confirmed hour production resumed survives a lost answer and marks its refusal in ${language}`, async ({
        page,
    }) => {
        const en = language === "en";
        const text = stopTexts[language];
        const refusal = en
            ? "Overlaps another outage."
            : "Başka bir kesintiyle çakışıyor.";
        await page.setViewportSize({ width: 390, height: 844 });
        const data = await site(page, role, language);
        data.fullStop = true;
        const sent: Record<string, unknown>[] = [];
        const confirmed = ["lost", "refused"];
        await page.route(
            /\/plants\/21\/(outages\/51\/resolve|change-requests\/incidents)\/$/,
            (route) => {
                const body = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                sent.push(body);
                if (!body.confirm_large_update)
                    return route.fulfill({
                        status: 409,
                        json: {
                            code: "outage_update_confirmation_required",
                            message: "Confirmation required.",
                            changed_days: 40,
                            first_date: "2026-11-04",
                            last_date: "2026-12-13",
                        },
                    });
                return confirmed.shift() === "lost"
                    ? route.abort("failed")
                    : route.fulfill({
                          status: 400,
                          json: {
                              code: "invalid_request",
                              message: refusal,
                              fields: { ends_at: refusal },
                          },
                      });
            },
        );
        await page.goto(outages);
        const stop = card(page, stopped.title);
        await stop
            .getByRole("button", { name: text.resumed, exact: true })
            .click();
        const time = stop.getByLabel(text.time, { exact: true });
        await time.fill("2026-12-14T09:30");
        const send = en ? "Send for approval" : text.save;
        const question = stop
            .locator(".notice")
            .filter({ hasText: en ? /of 40 days/ : /40 günün tahminini/ });
        const confirm = question.getByRole("button", {
            name: send,
            exact: true,
        });
        const alert = stop.getByRole("alert");
        const unknown = en ? "Outcome unknown" : "Sonuç bilinmiyor";

        await stop
            .locator("form")
            .getByRole("button", { name: send, exact: true })
            .click();
        await confirm.click();
        await expect(alert).toHaveCount(1);
        await expect(alert).toBeFocused();
        await expect(alert).toContainText(unknown);
        await expect(time).toHaveValue("2026-12-14T09:30");

        await confirm.click();
        await expect(alert).toContainText(refusal);
        await expect(alert).toHaveCount(1);
        await expect(alert).not.toContainText(unknown);
        await expect(alert).toBeFocused();
        await expect(question).toHaveCount(0);
        await expect(stop.locator(".field-error")).toHaveText(refusal);
        await alert.getByRole("button").click();
        await expect(time).toBeFocused();
        expect(sent.map((body) => !!body.confirm_large_update)).toEqual([
            false,
            true,
            true,
        ]);
        expect(sent[2]).toEqual(sent[1]);
    });

test("a viewer proposes when production resumed", async ({ page }) => {
    const data = await site(page, "viewer");
    data.fullStop = true;
    await page.goto(outages);
    const stop = card(page, stopped.title);
    await expect(
        stop.getByRole("button", { name: "Still stopped" }),
    ).toHaveCount(0);
    await stop.getByRole("button", { name: "Production resumed" }).click();
    await stop
        .getByLabel("Day and time production resumed")
        .fill("2026-12-14T09:30");
    await stop.getByRole("button", { name: "Send for approval" }).click();
    await expect.poll(() => data.writes).toHaveLength(1);
    expect(data.writes[0]).toMatchObject({
        path: expect.stringContaining("/change-requests/incidents/"),
    });
});

for (const screen of ["outages", "forecast"] as const) {
    test(`the hour being entered on ${screen} stays when production data ends the stop meanwhile`, async ({
        page,
    }) => {
        const data = await site(page);
        data.fullStop = true;
        await page.goto(plantPath + "/" + screen + "/");
        const stop =
            screen === "forecast"
                ? loss(page, stopped.title)
                : card(page, stopped.title);
        await stop.getByRole("button", { name: "Production resumed" }).click();
        const time = stop.getByLabel("Day and time production resumed");
        await time.fill("2026-12-14T09:30");
        data.closed = data.endedFromProduction = true;
        const reads = data.reads;
        await page.clock.setFixedTime(new Date("2026-12-14T12:10:00Z"));
        await page.evaluate(() =>
            document.dispatchEvent(
                new Event("visibilitychange", { bubbles: true }),
            ),
        );
        await expect.poll(() => data.reads).toBeGreaterThan(reads);
        if (screen === "outages")
            await expect(
                stop.getByText("Ended", { exact: true }),
            ).toBeVisible();
        await expect(time).toHaveValue("2026-12-14T09:30");
        await stop.getByRole("button", { name: "Save" }).click();
        await expect.poll(() => data.writes).toHaveLength(1);
        expect(data.writes[0]!.body).toMatchObject({
            expected_revision: 1,
            ends_at: "2026-12-14T06:30:00.000Z",
        });
        await expect(time).toHaveCount(0);
    });
}

test("an hour entered for a stop that a person ended meanwhile gives way to that end", async ({
    page,
}) => {
    const data = await site(page);
    data.fullStop = true;
    await page.goto(outages);
    const stop = card(page, stopped.title);
    await stop.getByRole("button", { name: "Production resumed" }).click();
    data.response = "conflict";
    await stop.getByRole("button", { name: "Save" }).click();
    await expect(
        page.getByText("Transformer fault: This record was already updated."),
    ).toBeVisible();
    await expect(
        stop.getByLabel("Day and time production resumed"),
    ).toHaveCount(0);
});

for (const fails of [false, true])
    test(`the hour being entered stays when the forecast as issued ${fails ? "cannot be read" : "is shown"}`, async ({
        page,
    }) => {
        const data = await site(page);
        data.fullStop = true;
        let issuedReads = 0;
        await page.route("**/plants/21/forecast/**", async (route) => {
            const url = new URL(route.request().url());
            const date = url.searchParams.get("date")!;
            const asIssued = url.searchParams.get("as_issued") === "true";
            if (asIssued) issuedReads++;
            if (asIssued && fails)
                return route.fulfill({
                    status: 503,
                    json: { detail: "Later." },
                });
            return route.fulfill({
                json: {
                    ...publishedForecast(60),
                    date,
                    assumed_state: null,
                    forecast_update: {
                        state: "updated",
                        updated_at: "2026-12-14T09:15:00Z",
                        as_issued_available: true,
                        showing_as_issued: asIssued,
                    },
                },
            });
        });
        await page.goto(forecast);
        const stop = loss(page, stopped.title);
        await stop.getByRole("button", { name: "Production resumed" }).click();
        const time = stop.getByLabel("Day and time production resumed");
        await time.fill("2026-12-14T09:30");
        const showIssued = page.getByRole("button", {
            name: /^Show the .* forecast$/,
        });
        await showIssued.click();
        await expect(
            fails
                ? page.getByRole("button", { name: "Try again" })
                : page.getByRole("button", { name: "Show current forecast" }),
        ).toBeVisible();
        if (fails) {
            await showIssued.click();
            await expect.poll(() => issuedReads).toBe(2);
        }
        await expect(stop).toBeVisible();
        await expect(time).toHaveValue("2026-12-14T09:30");
    });

for (const resting of [false, true])
    test(`one line stands above the open cancel form ${resting ? "without" : "after"} a question`, async ({
        page,
    }) => {
        const data = await site(page);
        data.resting = resting;
        await page.goto(outages);
        const record = page.locator("article.provenance").first();
        await record.getByText("Cancel this record").click();
        const form = record.locator("details[open]");
        await expect(form.getByRole("button", { name: "Close" })).toBeVisible();
        const line = await form.evaluate((details) => {
            const above = details.previousElementSibling!;
            const width = (value: string) => parseFloat(value);
            return (
                width(getComputedStyle(details).borderTopWidth) +
                (above.checkVisibility()
                    ? width(getComputedStyle(above).borderBottomWidth)
                    : 0)
            );
        });
        expect(line).toBe(1);
    });

test("Forecast keeps a resting loss line and return button for admin and member", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const stationRow = {
        ...panel,
        id: 61,
        title: "Station 4",
        effect: "stations_out",
        available_dc_mw: null,
        stations_out: [4],
        open_loss_question: null as
            "still_so" | "expected_return" | "ran_over" | null,
        open_loss_next_ask_on: "2026-12-15",
    };

    // Administrator: resting loss keeps its state line and return button, no Still out button.
    await site(page, "admin", "en");
    await page.route("**/plants/21/outages/?scope=open_loss", (route) =>
        route.fulfill({
            json: {
                ...paged([stationRow]),
                can_propose: false,
                proposal_unavailable_reason: null,
            },
        }),
    );
    await page.goto(forecast);
    const adminRegion = group(page);
    await expect(
        adminRegion.getByText("Inverter station 4 out since 7 Dec 2026.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        adminRegion.getByRole("button", {
            name: "Back in service",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        adminRegion.getByRole("button", { name: "Still out" }),
    ).toHaveCount(0);
    expect(
        await page.evaluate(
            () =>
                document.documentElement.scrollWidth -
                document.documentElement.clientWidth,
        ),
    ).toBe(0);

    // Member (viewer): resting loss keeps its line and return button; pending request replaces button with link.
    await site(page, "viewer", "en");
    let pendingId: number | null = null;
    await page.route("**/plants/21/outages/?scope=open_loss", (route) =>
        route.fulfill({
            json: {
                ...paged([{ ...stationRow, pending_request_id: pendingId }]),
                can_propose: true,
                proposal_unavailable_reason: null,
            },
        }),
    );
    await page.goto(forecast);
    await expect(
        group(page).getByText("Inverter station 4 out since 7 Dec 2026.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        group(page).getByRole("button", {
            name: "Back in service",
            exact: true,
        }),
    ).toBeVisible();
    pendingId = 88;
    await page.reload();
    await expect(
        group(page).getByText("Inverter station 4 out since 7 Dec 2026.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        group(page).getByRole("button", { name: "Back in service" }),
    ).toHaveCount(0);
    await expect(group(page).getByRole("link")).toHaveAttribute(
        "href",
        /\/inbox\/\?request=88$/,
    );
});

for (const language of ["en", "tr"] as const)
    test(`Forecast shows ran_over as one self-contained question in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await site(page, "admin", language);
        await page.route("**/plants/21/outages/?scope=open_loss", (route) =>
            route.fulfill({
                json: {
                    ...paged([
                        {
                            ...panel,
                            id: 61,
                            title: "Station 3",
                            effect: "stations_out",
                            available_dc_mw: null,
                            status: "resolved",
                            ends_at: "2026-12-13T21:00:00Z",
                            stations_out: [3],
                            open_loss_stations_back: [3],
                            open_loss_question: "ran_over",
                            open_loss_next_ask_on: null,
                        },
                        {
                            ...panel,
                            id: 62,
                            title: "Stations 4, 5, 6",
                            effect: "stations_out",
                            available_dc_mw: null,
                            status: "resolved",
                            ends_at: "2026-12-13T21:00:00Z",
                            stations_out: [4, 5, 6],
                            open_loss_stations_back: [4, 5],
                            open_loss_question: "ran_over",
                            open_loss_next_ask_on: null,
                        },
                        {
                            ...panel,
                            ...stopped,
                            id: 63,
                            status: "resolved",
                            ends_at: "2026-12-13T21:00:00Z",
                            open_loss_question: "ran_over",
                            open_loss_next_ask_on: null,
                        },
                    ]),
                    can_propose: false,
                    proposal_unavailable_reason: null,
                },
            }),
        );
        await page.goto(forecast);
        const region = group(
            page,
            language === "en"
                ? "Outages past their end"
                : "Süresi dolan kesintiler",
        );
        await expect(
            group(page, language === "en" ? question : "Devam eden kesintiler"),
        ).toHaveCount(0);
        await expect(
            region.getByText(
                language === "en"
                    ? "Inverter station 3 counts as in service again from today. Still out?"
                    : "3 numaralı inverter istasyonu bugünden itibaren yeniden devrede sayılıyor. Hâlâ devre dışı mı?",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            region.getByText(
                language === "en"
                    ? "Inverter stations 4, 5 count as in service again from today. Still out?"
                    : "4, 5 numaralı inverter istasyonları bugünden itibaren yeniden devrede sayılıyor. Hâlâ devre dışı mı?",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            region.getByText(
                language === "en"
                    ? "The plant counts as running again from today. Still stopped?"
                    : "Santral bugünden itibaren yeniden çalışıyor sayılıyor. Hâlâ duruyor mu?",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            region.getByText(
                language === "en"
                    ? /out since|recorded as stopped since/
                    : /tarihinden beri devre dışı|itibarıyla duruyor/,
            ),
        ).toHaveCount(0);
        await expect(
            region.getByRole("button", {
                name: language === "en" ? "Still out" : "Hâlâ devre dışı",
                exact: true,
            }),
        ).toHaveCount(2);
        await expect(
            region.getByRole("button", {
                name: language === "en" ? "Still stopped" : "Hâlâ duruyor",
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            region.getByRole("button", {
                name:
                    language === "en"
                        ? /Back in service|Production resumed/
                        : /Yeniden devrede|Üretim başladı/,
            }),
        ).toHaveCount(0);
        expect(
            await page.evaluate(
                () =>
                    document.documentElement.scrollWidth -
                    document.documentElement.clientWidth,
            ),
        ).toBe(0);
    });

test("a loss with nothing to answer is plain lines above the chart, not a card", async ({
    page,
}) => {
    const data = await site(page, "viewer");
    data.pending = true;
    await page.goto(forecast);
    const loss = group(page);
    const left = async (part: Locator) => (await part.boundingBox())!.x;
    const state = loss.getByText(/^Panel capacity in service is recorded as/);
    await expect(state).toBeVisible();
    // A card would indent its text from the heading.
    expect(await left(state)).toBe(
        await left(loss.getByRole("heading").first()),
    );
});

test("Forecast separates ran_over outages under Outages past their end and keeps an open return form in place when refreshed", async ({
    page,
}) => {
    await site(page, "admin", "en");
    let refreshedRow = false;
    let reads = 0;
    await page.route("**/plants/21/outages/?scope=open_loss", (route) => {
        reads += 1;
        return route.fulfill({
            json: {
                ...paged([
                    {
                        ...panel,
                        ...stopped,
                        id: 51,
                        ...(refreshedRow
                            ? {
                                  status: "resolved",
                                  ends_at: "2026-12-14T06:00:00Z",
                                  ended_from_production: true,
                                  open_loss_question: null,
                                  revision: 2,
                              }
                            : {}),
                    },
                    {
                        ...panel,
                        id: 61,
                        title: "Station 3",
                        effect: "stations_out",
                        available_dc_mw: null,
                        status: "resolved",
                        ends_at: "2026-12-13T21:00:00Z",
                        stations_out: [3],
                        open_loss_stations_back: [3],
                        open_loss_question: "ran_over",
                        open_loss_next_ask_on: null,
                    },
                ]),
                can_propose: false,
                proposal_unavailable_reason: null,
            },
        });
    });
    await page.goto(forecast);
    const ongoing = group(page, question);
    const ended = group(page, "Outages past their end");
    await expect(
        ongoing.getByRole("group", { name: stopped.title, exact: true }),
    ).toBeVisible();
    await expect(
        ongoing.getByRole("group", { name: "Station 3", exact: true }),
    ).toHaveCount(0);
    await expect(
        ended.getByRole("group", { name: "Station 3", exact: true }),
    ).toBeVisible();
    await expect(
        ended.getByRole("group", { name: stopped.title, exact: true }),
    ).toHaveCount(0);

    const stop = ongoing.getByRole("group", {
        name: stopped.title,
        exact: true,
    });
    await stop.getByRole("button", { name: "Production resumed" }).click();
    const time = stop.getByLabel("Day and time production resumed");
    await time.fill("2026-12-14T09:30");

    refreshedRow = true;
    const before = reads;
    await page.clock.setFixedTime(new Date("2026-12-14T12:10:00Z"));
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect.poll(() => reads).toBeGreaterThan(before);
    await expect(
        ongoing.getByRole("group", { name: stopped.title, exact: true }),
    ).toBeVisible();
    await expect(
        ended.getByRole("group", { name: stopped.title, exact: true }),
    ).toHaveCount(0);
    await expect(time).toHaveValue("2026-12-14T09:30");
});
