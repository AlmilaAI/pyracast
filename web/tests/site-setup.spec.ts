import type { Locator } from "@playwright/test";
import { test, expect, type Page } from "./support/test";
import { errorBody } from "./support/errors";
import { withFont } from "./support/font";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    user,
} from "./support/workspace";
import {
    expectCoordinateComposition,
    expectCoordinateDrop,
    expectCoordinatePastes,
    expectCoordinateReplacement,
    expectCoordinateTyping,
    paste,
} from "./support/coordinate-pastes";
import { accessibilityViolations } from "./support/accessibility";
import { downloadedPairs } from "./support/workbook";

const fallbackFont = "Arial, Liberation Sans, sans-serif";
const site = { ...region, plant, reminder: null };
const location = {
    ...region,
    id: 13,
    name: "North location",
    status: "pending",
    plant: null,
    reminder: null,
    attention: "setup_incomplete",
    edit_blocked_reason: null,
};

async function sites(page: Page, rows: unknown[]) {
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({ json: paged(rows) })
            : route.fallback(),
    );
}

async function asViewer(page: Page) {
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
}

type Language = "en" | "tr";

const roleWords = {
    en: {
        unfinished:
            "The workspace administrator needs to finish adding this plant.",
        refused: "Pyracast did not approve this plant",
        correct: "send it for approval again",
        decided: "Decision of",
    },
    tr: {
        unfinished:
            "Santral kaydını çalışma alanı yöneticisinin tamamlaması gerekiyor.",
        refused: "Pyracast bu santrali onaylamadı",
        correct: "yeniden onaya gönderin",
        decided: "tarihli karar",
    },
} as const;

async function asMember(
    page: Page,
    language: Language,
    role: "administrator" | "viewer" = "viewer",
) {
    const account = await mockApi(page);
    if (role === "viewer") await asViewer(page);
    if (language === "en") return;
    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: answer("SessionOutput", {
                ...sessionIdentity(account.current),
                language: "tr",
            }),
        }),
    );
}

async function openWizard(page: Page) {
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant", exact: true }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Plant name", { exact: true }).fill("West plant");
    await page.getByLabel("Latitude (°)").fill("37");
    await page.getByLabel("Longitude (°)").fill("31");
}

async function expectEmptyState(page: Page, title: string, level: 1 | 2) {
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { level: 1 })).toHaveText(
        level === 1 ? title : /^Plants\s*\d*$/,
    );
    const heading = main.getByRole("heading", { name: title, exact: true });
    await expect(heading).toBeVisible();
    const icon = main.locator(".empty svg");
    await expect(icon).toBeVisible();
    await expect(icon).toHaveAttribute("aria-hidden", "true");
    await expect(icon).toHaveAttribute("focusable", "false");
    const shapes = icon.locator("circle, path");
    await expect(shapes).toHaveCount(2);
    for (const shape of await shapes.all()) {
        await expect(shape).toHaveCSS("fill", "none");
        await expect(shape).toHaveCSS(
            "stroke",
            await shape.evaluate((element) => getComputedStyle(element).color),
        );
        await expect(shape).toHaveCSS("stroke-width", "2px");
        await expect(shape).toHaveCSS("stroke-linecap", "round");
    }
    const rayLength = await icon
        .locator("path")
        .evaluate((rays) => (rays as SVGPathElement).getTotalLength());
    expect(rayLength).toBeGreaterThan(0);
    await expect(
        main.getByRole("heading", { name: title, exact: true, level }),
    ).toBeVisible();
}

for (const [role, title, addPlant] of [
    ["administrator", "Start with your first plant", 1],
    ["viewer", "No plants yet.", 0],
] as const)
    test(`an empty portfolio presents the ${role} with a nested Plants heading and a decorative icon`, async ({
        page,
    }) => {
        await asMember(page, "en", role);
        await sites(page, []);
        await page.goto("/app/w/1/");
        await expect(
            page.getByRole("main").getByRole("button", {
                name: "Add plant",
                exact: true,
            }),
        ).toHaveCount(addPlant);
        await expectEmptyState(page, title, 2);
    });

test("a customer without a workspace sees a single page heading and a decorative icon", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    await page.goto("/app/w/");
    await expectEmptyState(page, "No workspace yet", 1);
});

test("the portfolio marks each plant that needs action and counts what a search shows", async ({
    page,
}) => {
    await mockApi(page);
    await sites(page, [
        { ...site, attention: null, edit_blocked_reason: null },
        {
            ...site,
            id: 12,
            name: "West location",
            status: "rejected",
            plant: { ...plant, id: 22, name: "West array" },
            attention: "review_rejected",
            edit_blocked_reason: null,
        },
        location,
        ...Array.from({ length: 6 }, (_, index) => ({
            ...site,
            id: 30 + index,
            name: `South site ${index + 1}`,
            plant: {
                ...plant,
                id: 40 + index,
                name: `South array ${index + 1}`,
            },
            attention: null,
            edit_blocked_reason: null,
        })),
    ]);
    await page.goto("/app/");
    const cards = page.locator(".plant-row");
    await expect(cards).toHaveCount(9);
    await expect(cards.filter({ hasText: "West array" })).toHaveText(
        /^West array .*Not approved$/,
    );
    await expect(cards.filter({ hasText: "North location" })).toContainText(
        "Finish adding the plant",
    );
    await page.getByLabel("Search plants").fill("west");
    await expect(cards).toHaveCount(1);
    await expect(
        page.getByRole("status").filter({ hasText: "1 of 9" }),
    ).toBeVisible();
    await page.getByLabel("Search plants").fill("Antalya solar park");
    await expect(cards).toHaveCount(0);
    await expect(
        page.getByRole("status").filter({ hasText: "0 of 9" }),
    ).toBeVisible();
    await expectEmptyState(page, "No matching plants", 2);
});

test("a member sees that an administrator finishes the setup", async ({
    page,
}) => {
    await mockApi(page);
    await asViewer(page);
    await sites(page, [location]);
    await page.goto("/app/");
    const card = page.getByRole("link", { name: /North location/ });
    await expect(card).toContainText("An administrator will finish it");
    await expect(card).not.toContainText("Finish adding the plant");
    await card.click();
    await expect(
        page.getByRole("button", { name: "All plants", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText(
            "The workspace administrator needs to finish adding this plant.",
        ),
    ).toBeVisible();
    await expect(page.getByLabel("Panel power (DC, MWp)")).toHaveCount(0);
});

test("a member opening an unfinished plant in Turkish reads that the administrator finishes adding it", async ({
    page,
}) => {
    await asMember(page, "tr");
    await sites(page, [location]);
    await page.goto("/app/w/1/plants/13/forecast/");
    await expect(
        page.getByText(roleWords.tr.unfinished, { exact: true }),
    ).toBeVisible();
    await expect(page.getByLabel("Panel gücü (DC, MWp)")).toHaveCount(0);
});

for (const language of ["en", "tr"] as const)
    test(`a member sees why Pyracast did not approve a plant whose adding is unfinished (${language})`, async ({
        page,
    }) => {
        const words = roleWords[language];
        await asMember(page, language);
        await sites(page, [
            {
                ...location,
                status: "rejected",
                attention: "review_rejected",
                reviewed_at: "2026-01-02T09:00:00Z",
                review_reason: "The coordinates point to the sea.",
            },
        ]);
        await page.goto("/app/w/1/plants/13/forecast/");
        const notice = page.locator(".notice").filter({
            hasText: words.refused,
        });
        await expect(notice).toContainText("The coordinates point to the sea.");
        await expect(notice).not.toContainText(words.correct);
        await expect(notice).not.toContainText(words.decided);
        await expect(notice.getByRole("button")).toHaveCount(0);
        await expect(page.getByText(words.unfinished)).toHaveCount(0);
    });

for (const language of ["en", "tr"] as const)
    test(`a member sees why Pyracast did not approve a plant without the action to send it again (${language})`, async ({
        page,
    }) => {
        const words = roleWords[language];
        await asMember(page, language);
        await sites(page, [
            {
                ...site,
                status: "rejected",
                attention: "review_rejected",
                edit_blocked_reason: null,
                reviewed_at: "2026-01-02T09:00:00Z",
                review_reason:
                    "The declared capacity does not match the licence.",
            },
        ]);
        await page.goto("/app/w/1/plants/11/forecast/");
        const notice = page.locator(".notice").filter({
            hasText: words.refused,
        });
        await expect(notice).toContainText(
            "The declared capacity does not match the licence.",
        );
        await expect(notice).not.toContainText(words.correct);
        await expect(notice).not.toContainText(words.decided);
        await expect(notice.getByRole("button")).toHaveCount(0);
    });

test("finishing a plant that Pyracast did not approve shows the reason and asks to send it again", async ({
    page,
}) => {
    await mockApi(page);
    await sites(page, [
        {
            ...location,
            status: "rejected",
            attention: "review_rejected",
            reviewed_at: "2026-01-02T09:00:00Z",
            review_reason: "The coordinates point to the sea.",
        },
    ]);
    await page.goto("/app/w/1/plants/13/forecast/");
    const section = page.locator("section.onboarding");
    await expect(
        section.getByText(
            "Pyracast did not approve this plant: The coordinates point to the sea. Correct it and send it for approval again.",
            { exact: true },
        ),
    ).toBeVisible();
});

test("finishing a plant Pyracast did not approve saves its technical details and the plant page sends it again", async ({
    page,
}) => {
    await mockApi(page);
    const refused = {
        ...location,
        status: "rejected",
        attention: "review_rejected",
        reviewed_at: "2026-01-02T09:00:00Z",
        review_reason: "The declared capacity does not match the licence.",
    };
    const added = { ...plant, region_id: 13 };
    let current: Record<string, unknown> = refused;
    const writes: string[] = [];
    page.on("request", (request) => {
        const path = new URL(request.url()).pathname;
        if (path.startsWith("/api/") && request.method() !== "GET")
            writes.push(`${request.method()} ${path}`);
    });
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({ json: paged([current]) })
            : route.fallback(),
    );
    await page.route("**/api/tenants/1/regions/13/plants/", (route) => {
        current = { ...refused, plant: added };
        return route.fulfill({ json: added });
    });
    await page.route("**/api/tenants/1/regions/13/resubmit/", (route) => {
        expect(route.request().postDataJSON()).toEqual({
            expected_revision: 1,
        });
        current = { ...current, status: "pending", attention: null };
        return route.fulfill({
            json: answer("RegionOutput", {
                ...region,
                id: 13,
                name: "North location",
                status: "pending",
            }),
        });
    });
    await page.goto("/app/w/1/plants/13/forecast/");
    const wizard = page.locator("section.onboarding");
    await fillDeclaration(wizard);
    await expect(
        wizard.getByText(
            "After saving, choose Send for approval again on the plant page.",
            { exact: true },
        ),
    ).toHaveCount(0);
    await expect(
        wizard.getByText(
            "Pyracast checks the plant; forecasts start after approval.",
        ),
    ).toHaveCount(0);
    await expect(
        wizard.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    await wizard
        .getByRole("button", { name: "Save technical details" })
        .click();

    const notice = page.getByRole("status").filter({
        hasText: "Pyracast did not approve this plant:",
    });
    await expect(notice).toContainText(
        "The declared capacity does not match the licence.",
    );
    await expect(page.locator("section.onboarding")).toHaveCount(0);
    expect(writes).toEqual([
        "POST /api/tenants/1/sites/preview/",
        "POST /api/tenants/1/regions/13/plants/",
    ]);
    await notice
        .getByRole("button", { name: "Send for approval again" })
        .click();

    await expect(
        page.locator(".plant-identity .tag", { hasText: "In review" }),
    ).toBeVisible();
    await expect(
        page.getByText("Pyracast did not approve this plant."),
    ).toHaveCount(0);
    expect(writes).toEqual([
        "POST /api/tenants/1/sites/preview/",
        "POST /api/tenants/1/regions/13/plants/",
        "POST /api/tenants/1/regions/13/resubmit/",
    ]);
});

test("complete setup asks only for the technical details and shows the location it keeps", async ({
    page,
}) => {
    await mockApi(page);
    await sites(page, [location]);
    await page.goto("/app/");
    await page.getByRole("link", { name: /Finish adding the plant/ }).click();
    await expect(
        page.getByRole("heading", { name: "Finish adding the plant" }),
    ).toBeVisible();
    await expect(page.getByText("Step 1 of 4")).toBeVisible();
    await expect(page.getByText("36.9°, 30.7°")).toBeVisible();
    await expect(page.getByLabel("Latitude (°)")).toHaveCount(0);
});

test("a suspended location without a plant says why its setup cannot be completed", async ({
    page,
}) => {
    await mockApi(page);
    await sites(page, [
        { ...location, status: "suspended", edit_blocked_reason: "suspended" },
    ]);
    const writes: string[] = [];
    page.on("request", (request) => {
        if (request.method() === "POST") writes.push(request.url());
    });
    await page.goto("/app/");
    await page.getByRole("link", { name: /North location/ }).click();
    await expect(
        page.getByText(
            "The plant is suspended, so its technical details cannot be changed. Write to Pyracast: info@pyracast.app",
        ),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Continue", exact: true }),
    ).toHaveCount(0);
    expect(writes).toEqual([]);
});

test("a location check outside the supported area focuses latitude", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const message =
        "Forecasts are not yet available for plants at this location.";
    await page.route("**/sites/location-check/", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody(
                "invalid_request",
                "Check the highlighted values and try again.",
                {
                    fields: { latitude: message },
                },
            ),
        }),
    );
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const latitude = page.getByLabel(/^Latitude/);
    await expect(latitude).toBeFocused();
    await expect(latitude).toHaveAttribute("aria-invalid", "true");
    await expect(page.getByText(message)).toBeVisible();
    await expect(page.getByText("Step 1 of 5")).toBeVisible();
    await expect(page.getByLabel("Plant name", { exact: true })).toHaveValue(
        "West plant",
    );
});

test("new plants start on the location step with 5 steps", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page, { empty: true });
    await openWizard(page);
    const wizard = page.locator(".onboarding");
    await expect(wizard.getByText("Step 1 of 5")).toBeVisible();
    await expect(wizard.getByRole("textbox")).toHaveCount(3);
    await expect(
        wizard.getByLabel("Plant name", { exact: true }),
    ).not.toHaveAttribute("placeholder");
    await expect(wizard.getByLabel("Time zone")).toHaveCount(0);
    await expect
        .soft(page.getByText("Start with your first plant"))
        .toHaveCount(0);
    await expect
        .soft(
            page.getByText(
                "For most licensed plants, the plant name or EIC code is enough.",
            ),
        )
        .toHaveCount(0);
    expect(await accessibilityViolations(page, ".onboarding")).toEqual([]);
    for (const width of [320, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        for (const font of [null, fallbackFont])
            await withFont(page, font, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            });
    }
    const fieldY = (label: string) =>
        wizard
            .getByLabel(label, { exact: true })
            .evaluate((field) => field.getBoundingClientRect().y);
    const [name, latitude, longitude] = await Promise.all([
        fieldY("Plant name"),
        fieldY("Latitude (°)"),
        fieldY("Longitude (°)"),
    ]);
    expect(latitude).toBe(longitude);
    expect(latitude).toBeLessThan(name);
});

for (const status of ["pending", "rejected", "approved"] as const) {
    test(`a stored ${status} location starts on the mount step with name first`, async ({
        page,
    }) => {
        await mockApi(page);
        await sites(page, [{ ...location, status }]);
        await page.goto("/app/w/1/plants/13/forecast/");
        const wizard = page.locator(".onboarding");
        await expect(wizard).toBeVisible();
        await expect(
            wizard.getByRole("heading", {
                name: "Finish adding the plant",
                level: 1,
            }),
        ).toBeVisible();
        await expect(wizard.getByText("Step 1 of 4")).toBeVisible();
        await expect(
            wizard.getByLabel("Plant name", { exact: true }),
        ).toHaveValue("North location");
        await expect(
            wizard.getByRole("button", { name: "Back", exact: true }),
        ).toHaveCount(0);
        await fillDeclaration(wizard);
        await expect(
            wizard.getByRole("button", {
                name:
                    status === "pending"
                        ? "Send for approval"
                        : "Save technical details",
                exact: true,
            }),
        ).toBeVisible();
    });
}

test("the mount step with its cards fits a phone width under the fallback font", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/sites/location-check/", (route) =>
        route.fulfill({ status: 204 }),
    );
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(page.getByLabel(/On land, sun-tracking/)).toBeVisible();
    for (const width of [320, 390]) {
        await page.setViewportSize({ width, height: 844 });
        for (const font of [null, fallbackFont])
            await withFont(page, font, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            });
    }
});

test("Continue checks an available point once before any save", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const checked: unknown[] = [];
    await page.route("**/sites/location-check/", (route) => {
        checked.push(route.request().postDataJSON());
        return route.fulfill({ status: 204 });
    });
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(page.getByText("Step 2 of 5")).toBeVisible();
    expect(checked).toEqual([{ latitude: 37, longitude: 31 }]);
});

test("a duplicate location check offers the existing plant until a coordinate changes", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/sites/location-check/", (route) =>
        route.fulfill({
            status: 400,
            json: {
                ...errorBody(
                    "location_already_exists",
                    "A plant already exists here.",
                ),
                region_id: 11,
            },
        }),
    );
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const existing = page.getByRole("button", { name: "Open existing plant" });
    await expect(existing).toBeFocused();
    await page.getByLabel(/^Latitude/).fill("38");
    await expect(existing).toHaveCount(0);
});

test("network and throttle refusals during the location check can be tried again", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    let checks = 0;
    await page.route("**/sites/location-check/", (route) => {
        checks++;
        if (checks === 1) return route.abort("failed");
        if (checks === 2)
            return route.fulfill({
                status: 429,
                json: errorBody("throttled", "Wait."),
            });
        return route.fulfill({ status: 204 });
    });
    await openWizard(page);
    const next = page.getByRole("button", { name: "Continue", exact: true });
    const failure = page.getByText(
        "The location could not be checked right now. Try again shortly.",
    );
    await next.click();
    await expect(failure).toBeVisible();
    await next.click();
    await expect(failure).toBeVisible();
    await next.click();
    await expect(page.getByText("Step 2 of 5")).toBeVisible();
    expect(checks).toBe(3);
});

test("Continue waits for the recycle bin and checks only after declining restore", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const trash = Promise.withResolvers<void>();
    let checks = 0;
    await page.route("**/trash/regions/", async (route) => {
        await trash.promise;
        await route.fulfill({
            json: paged([binned(15, "Old plant", "2026-11-10T12:00:00Z")]),
        });
    });
    await page.route("**/sites/location-check/", (route) => {
        checks++;
        return route.fulfill({ status: 204 });
    });
    await openWizard(page);
    try {
        await page
            .getByRole("button", { name: "Continue", exact: true })
            .click();
        await expect(
            page.getByRole("button", { name: "Checking location…" }),
        ).toBeDisabled();
    } finally {
        trash.resolve();
    }
    const offer = page.getByRole("button", { name: "Add a new plant here" });
    await expect(offer).toBeVisible();
    expect(checks).toBe(0);
    await offer.click();
    await expect(page.getByText("Step 2 of 5")).toBeVisible();
    expect(checks).toBe(1);
});

for (const result of ["binned", "unavailable"] as const) {
    test(`Continue uses a fresh recycle-bin result when the list was cached (${result})`, async ({
        page,
    }) => {
        await mockApi(page, { empty: true });
        let cached = false;
        let checks = 0;
        await page.route("**/trash/regions/", (route) => {
            if (!cached) return route.fulfill({ json: paged([]) });
            return result === "binned"
                ? route.fulfill({
                      json: paged([
                          binned(15, "Old plant", "2026-11-10T12:00:00Z"),
                      ]),
                  })
                : route.fulfill({
                      status: 503,
                      json: errorBody(
                          "busy",
                          "The recycle bin is unavailable.",
                      ),
                  });
        });
        await page.route("**/sites/location-check/", (route) => {
            checks++;
            return route.fulfill({ status: 204 });
        });
        await openWizard(page);
        const next = page.getByRole("button", {
            name: "Continue",
            exact: true,
        });
        await next.click();
        await page.getByRole("button", { name: "Back", exact: true }).click();
        cached = true;
        checks = 0;
        await next.click();
        if (result === "binned")
            await expect(
                page.getByRole("button", { name: "Restore Old plant" }),
            ).toBeVisible();
        else
            await expect(
                page.getByText(
                    "The location could not be checked right now. Try again shortly.",
                    {
                        exact: true,
                    },
                ),
            ).toBeVisible();
        expect(checks).toBe(0);
    });
}

test("an answer for coordinates that changed cannot advance the wizard", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const check = Promise.withResolvers<void>();
    await page.route("**/sites/location-check/", async (route) => {
        await check.promise;
        await route.fulfill({ status: 204 });
    });
    await openWizard(page);
    const latitude = page.getByLabel(/^Latitude/);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    try {
        await expect(
            page.getByRole("button", { name: "Checking location…" }),
        ).toBeDisabled();
        await latitude.fill("38");
    } finally {
        check.resolve();
    }
    await expect(
        page.getByRole("button", { name: "Continue", exact: true }),
    ).toBeEnabled();
    await expect(latitude).toHaveValue("38");
    await expect(page.getByText("Step 1 of 5")).toBeVisible();
});

test("an open wizard keeps its input while a site refresh fails", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    let fail = false;
    await page.route("**/api/tenants/1/sites/", (route) =>
        fail && route.request().method() === "GET"
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Site refresh temporarily failed."),
              })
            : route.fallback(),
    );
    await openWizard(page);
    fail = true;
    await page.clock.fastForward(120_000);
    await expect(page.locator("main").getByRole("alert")).toContainText(
        "Site refresh temporarily failed.",
    );
    await expect(page.getByLabel("Plant name", { exact: true })).toHaveValue(
        "West plant",
    );
    await expect(page.getByLabel("Latitude (°)")).toHaveValue("37");
});

test("Cancel waits while the plant is submitted", async ({ page }) => {
    await mockApi(page, { empty: true });
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/api/tenants/1/sites/", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        await held;
        return route.fallback();
    });
    await openWizard(page);
    await fillNewDeclaration(page);
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(
        page.getByRole("button", { name: "Cancel", exact: true }),
    ).toBeDisabled();
    release();
    await expect(
        page.getByRole("heading", { name: "West plant" }),
    ).toBeVisible();
});

test("pasting a coordinate pair into latitude fills both fields", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant", exact: true }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await expect(
        page.getByText(
            "In a map app, press and hold the middle of the panels, then copy the two numbers and paste them here.",
        ),
    ).toBeVisible();
    const latitude = page.getByLabel("Latitude (°)");
    expect(await paste(latitude, "41.0082, 28.9784")).toBe(true);
    await expect(latitude).toHaveValue("41.0082");
    await expect(page.getByLabel("Longitude (°)")).toHaveValue("28.9784");
});

test("a plant in the recycle bin at the entered location is offered for restore first", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    let restored = false;
    const posts: string[] = [];
    await page.route("**/api/tenants/1/trash/regions/", (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 15,
                    name: "Old location",
                    plant_name: "Old plant",
                    latitude: 37,
                    longitude: 31,
                    deleted_at: "2026-11-10T12:00:00Z",
                    purge_after: "2026-12-10T12:00:00Z",
                    restore_blocker: null,
                },
            ]),
        }),
    );
    await page.route("**/api/tenants/1/regions/15/restore/", (route) => {
        restored = true;
        return route.fulfill({ json: { ...region, id: 15 } });
    });
    page.on("request", (request) => {
        if (request.method() === "POST")
            posts.push(new URL(request.url()).pathname);
    });
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const offer = page.getByRole("group", {
        name: "Old plant deleted.",
    });
    await expect(offer).toContainText(
        "Restoring a plant keeps its settings, production history and forecast history. A new plant at the same location cannot recover them.",
    );
    await expect(
        offer.getByRole("button", { name: "Restore Old plant" }),
    ).toBeFocused();
    await offer.getByRole("button", { name: "Add a new plant here" }).click();
    await expect(page.getByText("Step 2 of 5")).toBeVisible();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page
        .getByRole("group", {
            name: "Old plant deleted.",
        })
        .getByRole("button", { name: "Restore Old plant" })
        .click();
    await expect(page).toHaveURL("/app/w/1/plants/15/forecast/");
    expect(restored).toBe(true);
    expect(posts).toEqual([
        "/api/tenants/1/sites/location-check/",
        "/api/tenants/1/regions/15/restore/",
    ]);
});

test("a refused duplicate location offers to open the plant that holds it", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/sites/location-check/", (route) =>
        route.fulfill({ status: 204 }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "POST"
            ? route.fulfill({
                  status: 400,
                  json: {
                      ...errorBody(
                          "location_already_exists",
                          "This workspace already has a plant at this location. Open the existing plant.",
                      ),
                      region_id: 11,
                  },
              })
            : route.fallback(),
    );
    await openWizard(page);
    await fillNewDeclaration(page);
    await page.getByRole("button", { name: "Send for approval" }).click();
    const existing = page.getByRole("button", { name: "Open existing plant" });
    await expect(existing).toBeFocused();
    await expect(page.getByLabel("Latitude (°)")).toBeVisible();
    await existing.click();
    await expect(page).toHaveURL("/app/w/1/plants/11/forecast/");
});

test("a suspended plant shows its technical details read-only with the reason", async ({
    page,
}) => {
    await mockApi(page);
    const parameters = { ...plant.parameters, inverter_capacity_mw: null };
    const capacity = {
        ...plant.capacity,
        rows: plant.capacity.rows.map((row) => ({
            ...row,
            inverter_capacity_mw: null,
        })),
    };
    await sites(page, [
        {
            ...site,
            plant: {
                ...plant,
                parameters,
                capacity,
                current_configuration: {
                    ...plant.current_configuration,
                    ...parameters,
                },
            },
            status: "suspended",
            edit_blocked_reason: "suspended",
            attention: "suspended",
        },
    ]);
    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    await expect(
        page.getByText(
            "The plant is suspended, so its technical details cannot be changed. Write to Pyracast: info@pyracast.app",
        ),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Save technical details" }),
    ).toHaveCount(0);
    await expect(page.getByLabel("Plant name")).toHaveCount(0);
    await expect(page.getByText("Panel power (DC) 5 MWp")).toBeVisible();
    await expect(
        page.getByRole("button", {
            name: "Download technical details (Excel)",
        }),
    ).toBeVisible();
    const details = page.locator("section").filter({
        has: page.getByRole("heading", {
            name: "Technical details",
            exact: true,
        }),
    });
    await expect(details.locator("dl dt")).toContainText(["EIC code"]);
    const optional = details.locator("dl div").filter({
        has: page.locator("dt").filter({
            hasText: /^EIC code$/,
        }),
    });
    await expect(optional.locator("dt + dd")).toHaveText(["Not set"]);
    const inverter = page.locator("dl div").filter({
        has: page.locator("dt").filter({
            hasText: /^Inverter capacity$/,
        }),
    });
    await expect(inverter.locator("dt + dd")).toHaveText("Not known");
});

test("the plant file is offered with the technical details", async ({
    page,
}) => {
    await mockApi(page);
    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    await expect(
        page.getByRole("button", {
            name: "Download technical details (Excel)",
        }),
    ).toBeVisible();
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download technical details (Excel)" })
        .click();
    const record = await downloadedPairs(await download);
    expect(record).toMatchObject({
        Plant: "East array",
        "Panel power (DC, MWp)": 5,
        "Inverter capacity (MW AC)": 4,
        "Grid export limit (MW)": 4,
    });
    await expect(page.getByText("36.9°, 30.7°")).toBeVisible();
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    await expect(
        page.getByRole("button", {
            name: "Download technical details (Excel)",
        }),
    ).toHaveCount(0);
});

for (const role of ["admin", "viewer"] as const)
    test(`a pending plant says it waits for Pyracast instead of an empty forecast: ${role}`, async ({
        page,
    }) => {
        await mockApi(page);
        if (role === "viewer") await asViewer(page);
        await sites(page, [
            {
                ...site,
                status: "pending",
                plant: { ...plant, current_configuration: null },
            },
        ]);
        await page.goto("/app/w/1/plants/11/forecast/");
        await expect(
            page.locator(".plant-identity .tag", { hasText: "In review" }),
        ).toBeVisible();
        await expect(page.getByText("No forecast for this day.")).toHaveCount(
            0,
        );
    });

async function fillDeclaration(root: Page | Locator) {
    await root.getByLabel(/On land, sun-tracking/).check();
    await root.getByRole("button", { name: "Continue", exact: true }).click();
    await root.getByLabel(/^Licensed/).check();
    await root.getByLabel(/The plant's own company/).check();
    await root.getByRole("button", { name: "Continue", exact: true }).click();
    await root.getByLabel("Panel power (DC)").fill("5");
    await root.getByLabel("Enter power (MW)").check();
    await root.locator('input[name="permitted_power_text"]').fill("4");
    await root
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await root.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(
        root.getByRole("heading", { name: "Check and send" }),
    ).toBeVisible();
}

async function fillNewDeclaration(page: Page) {
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await fillDeclaration(page);
}

function refuse(page: Page, fields: Record<string, string>) {
    return page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "POST"
            ? route.fulfill({
                  status: 400,
                  json: errorBody(
                      "invalid_request",
                      "Check the highlighted values and try again.",
                      { fields },
                  ),
              })
            : route.fallback(),
    );
}

const binned = (id: number, name: string, deleted_at: string) => ({
    id,
    name,
    plant_name: name,
    latitude: 37,
    longitude: 31,
    deleted_at,
    purge_after: "2026-12-30T12:00:00Z",
    restore_blocker: null,
});

test("a pasted single number with a decimal comma is not split into a pair", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant", exact: true }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    const latitude = page.getByLabel("Latitude (°)");
    await latitude.focus();
    expect(await paste(latitude, "41,0082")).toBe(true);
    await expect(latitude).toHaveValue("41.0082");
    await expect(page.getByLabel("Longitude (°)")).toHaveValue("");
});

test("a refusal of fields on two steps opens the earlier step on its refused field", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await refuse(page, {
        dc_capacity_mw: "Enter a positive capacity.",
        latitude: "Check the latitude.",
    });
    await openWizard(page);
    await fillNewDeclaration(page);
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page.getByLabel("Latitude (°)")).toBeFocused();
});

test("a refused field no step holds stays on the plant step with its message", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await refuse(page, { "plant.serial": "The serial number is unknown." });
    await openWizard(page);
    await fillNewDeclaration(page);
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "The serial number is unknown." }),
    ).toBeVisible();
    await expect(page.getByText("Step 5 of 5")).toBeVisible();
});

test("a second submit before the first answer sends one request", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    let posts = 0;
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/api/tenants/1/sites/", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        posts++;
        await held;
        return route.fallback();
    });
    await openWizard(page);
    await fillNewDeclaration(page);
    const form = page.locator("section.onboarding form");
    await form.evaluate((form: HTMLFormElement) => {
        form.requestSubmit();
        form.requestSubmit();
    });
    await expect.poll(() => posts).toBe(1);
    release();
    await expect(
        page.getByRole("heading", { name: "West plant" }),
    ).toBeVisible();
    expect(posts).toBe(1);
});

test("a restore through the wizard holds the form but not the person", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/api/tenants/1/trash/regions/", (route) =>
        route.fulfill({
            json: paged([binned(15, "Old plant", "2026-11-10T12:00:00Z")]),
        }),
    );
    let restores = 0;
    await page.route("**/api/tenants/1/regions/15/restore/", () => {
        restores++;
    });
    await page.route("**/api/tenants/1/members/", (route) =>
        route.fulfill({
            json: answer("WorkspaceMembersOutput", {
                members: [{ id: user.id, email: user.email, role: "admin" }],
                plants_at_recipient_limit: 0,
            }),
        }),
    );
    await page.route("**/api/tenants/1/invitations/", (route) =>
        route.fulfill({
            json: answer("WorkspaceInvitationsOutput", { invitations: [] }),
        }),
    );
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("button", { name: "Restore Old plant" }).click();
    await expect(
        page.getByRole("button", { name: "Cancel", exact: true }),
    ).toBeDisabled();
    await expect(
        page.getByRole("button", { name: "Restoring…" }),
    ).toBeDisabled();
    await expect(page.getByLabel("Latitude (°)")).toBeDisabled();
    await page.getByRole("button", { name: "Members", exact: true }).click();
    await expect(page).toHaveURL("/app/w/1/members/");
    await expect(
        page.getByRole("main").getByText(user.email, { exact: true }),
    ).toBeVisible();
    expect(restores).toBe(1);
});

test("the bin offer names the most recently deleted plant at the place and says there are more", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/api/tenants/1/trash/regions/", (route) =>
        route.fulfill({
            json: paged([
                binned(15, "Old plant", "2026-10-25T12:00:00Z"),
                binned(16, "Newer plant", "2026-11-20T12:00:00Z"),
            ]),
        }),
    );
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const offer = page.getByRole("group", {
        name: "Newer plant deleted.",
    });
    await expect(offer).toContainText(
        "Other plants at this location were deleted.",
    );
    await expect(
        offer.getByRole("button", { name: "Restore Newer plant" }),
    ).toBeFocused();
});

test("a blocked location without a plant is opened, not offered for setup", async ({
    page,
}) => {
    await mockApi(page);
    await sites(page, [
        {
            ...location,
            status: "suspended",
            attention: "suspended",
            edit_blocked_reason: "suspended",
        },
    ]);
    await page.goto("/app/");
    const card = page.getByRole("link", { name: /North location/ });
    await expect(card).toContainText(
        "Forecasts for this plant are stopped. Write to Pyracast: info@pyracast.app",
    );
    await expect(card).not.toContainText("Finish adding the plant");
});

const blockedSettings = {
    en: {
        heading: "Technical details",
        notice: "The plant is suspended, so its technical details cannot be changed. Write to Pyracast: info@pyracast.app",
        viewerNotice:
            "Forecasts for this plant are stopped. Write to Pyracast: info@pyracast.app",
        anyBlock: /technical details cannot be changed/,
    },
    tr: {
        heading: "Teknik bilgiler",
        notice: "Santral askıya alındığı için teknik bilgileri değiştirilemez. Pyracast'e yazın: info@pyracast.app",
        viewerNotice:
            "Bu santralin tahminleri durduruldu. Pyracast'e yazın: info@pyracast.app",
        anyBlock: /teknik bilgileri.*değiştirilemez/i,
    },
};

for (const language of ["en", "tr"] as const)
    for (const role of ["administrator", "viewer"] as const)
        test(`a suspended location without a plant shows the role's setup notice (${language}, ${role})`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            await asMember(page, language, role);
            await sites(page, [
                {
                    ...location,
                    status: "suspended",
                    edit_blocked_reason: "suspended",
                },
            ]);
            await page.goto("/app/w/1/plants/13/forecast/");

            const editBlock = page.getByText(blockedSettings[language].notice, {
                exact: true,
            });
            if (role === "administrator") await expect(editBlock).toBeVisible();
            else {
                await expect(page.locator(".notice")).toHaveText(
                    blockedSettings[language].viewerNotice,
                );
                await expect(editBlock).toHaveCount(0);
            }
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(390);
        });

for (const language of ["en", "tr"] as const)
    for (const role of ["administrator", "viewer"] as const)
        test(`a technical edit restriction is shown only to an administrator (${language}, ${role})`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            await asMember(page, language, role);
            await sites(page, [
                {
                    ...site,
                    status: "suspended",
                    attention: null,
                    edit_blocked_reason: "suspended",
                },
            ]);
            const labels = blockedSettings[language];
            await page.goto("/app/");
            const card = page.getByRole("link", { name: /East array/ });
            await expect(card).toBeVisible();
            await expect(card.locator(".plant-row-problem")).toHaveCount(0);

            await page.goto("/app/w/1/plants/11/settings/?view=configuration");
            await expect(
                page.getByRole("heading", {
                    name: labels.heading,
                    exact: true,
                }),
            ).toBeVisible();
            if (role === "administrator")
                await expect(
                    page.getByText(labels.notice, { exact: true }),
                ).toBeVisible();
            else await expect(page.getByText(labels.anyBlock)).toHaveCount(0);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(390);
        });

type Entry = "typed" | "pasted";

async function enter(field: Locator, text: string, entry: Entry) {
    await field.fill("");
    if (entry === "typed") {
        await field.pressSequentially(text);
        return;
    }
    await field.focus();
    expect(await paste(field, text)).toBe(true);
}

const labels = {
    en: {
        addPlant: "Add plant",
        manual: "My plant is not listed or has no licence",
        name: "Plant name",
        latitude: "Latitude (°)",
        longitude: "Longitude (°)",
        continue: "Continue",
        licensed: /^Licensed/,
        selfSeller: "The plant's own company",
        capacity: "Panel power (DC)",
        enterPower: "Enter power (MW)",
        submit: "Send for approval",
        mounting: /On land, sun-tracking/,
        start: "When did the plant start producing?",
        requestChange: "Change",
        submitRequest: "Send for approval",
    },
    tr: {
        addPlant: "Santral ekle",
        manual: "Santralim listede yok veya lisanssız",
        name: "Santral adı",
        latitude: "Enlem (°)",
        longitude: "Boylam (°)",
        continue: "Devam et",
        licensed: /^Lisanslı/,
        selfSeller: "Santralin kendi şirketi",
        capacity: "Panel gücü (DC)",
        enterPower: "Güç girin (MW)",
        submit: "Onaya gönder",
        mounting: /Arazide, güneşi izleyen/,
        start: "Santral ne zaman üretime başladı?",
        requestChange: "Değiştir",
        submitRequest: "Onaya gönder",
    },
} as const;

for (const language of ["en", "tr"] as const)
    for (const locale of ["en-US", "tr-TR"])
        test.describe(`a ${language} session in a ${locale} browser`, () => {
            test.use({ locale });
            const text = labels[language];
            for (const entry of ["typed", "pasted"] as const) {
                test(`decimal commas ${entry} into the wizard's coordinates are sent as those numbers`, async ({
                    page,
                    baseURL,
                }) => {
                    await mockApi(page, { empty: true });
                    await page.context().addCookies([
                        {
                            name: "pyracast_language",
                            value: language,
                            url: baseURL!,
                        },
                    ]);
                    const sent: unknown[] = [];
                    await page.route("**/api/tenants/1/sites/", (route) => {
                        if (route.request().method() === "POST")
                            sent.push(route.request().postDataJSON());
                        return route.fallback();
                    });
                    await page.goto("/app/");
                    await page
                        .getByRole("button", { name: text.addPlant })
                        .click();
                    await page
                        .getByRole("button", { name: text.manual })
                        .click();
                    await page
                        .getByLabel(text.name, { exact: true })
                        .fill("West plant");
                    const latitude = page.getByLabel(text.latitude);
                    const longitude = page.getByLabel(text.longitude);
                    await expect(latitude).toHaveAttribute(
                        "inputmode",
                        "decimal",
                    );
                    await expect(longitude).toHaveAttribute(
                        "inputmode",
                        "decimal",
                    );
                    await enter(latitude, "41,0082", entry);
                    await enter(longitude, "17,5", entry);
                    await expect(latitude).toHaveValue(
                        language === "en" ? "41.0082" : "41,0082",
                    );
                    await expect(longitude).toHaveValue(
                        entry === "pasted" && language === "en"
                            ? "17.5"
                            : "17,5",
                    );
                    await page
                        .getByRole("button", {
                            name: text.continue,
                            exact: true,
                        })
                        .click();
                    await page.getByLabel(text.mounting).check();
                    await page
                        .getByRole("button", {
                            name: text.continue,
                            exact: true,
                        })
                        .click();
                    await page.getByLabel(text.licensed).check();
                    await page
                        .getByRole("radio", {
                            name: text.selfSeller,
                            exact: true,
                        })
                        .check();
                    await page
                        .getByRole("button", {
                            name: text.continue,
                            exact: true,
                        })
                        .click();
                    await page.getByLabel(text.capacity).fill("5");
                    await page.getByLabel(text.enterPower).check();
                    await page
                        .locator('input[name="permitted_power_text"]')
                        .fill("4");
                    await page.getByLabel(text.start).fill("2025-10-01");
                    await page
                        .getByRole("button", {
                            name: text.continue,
                            exact: true,
                        })
                        .click();
                    await page
                        .getByRole("button", { name: text.submit })
                        .click();
                    await expect.poll(() => sent.length).toBe(1);
                    expect(sent[0]).toMatchObject({
                        latitude: 41.0082,
                        longitude: 17.5,
                    });
                });

                test(`decimal commas ${entry} into a location request are sent as those numbers`, async ({
                    page,
                    baseURL,
                }) => {
                    await mockApi(page);
                    await page.context().addCookies([
                        {
                            name: "pyracast_language",
                            value: language,
                            url: baseURL!,
                        },
                    ]);
                    const sent: unknown[] = [];
                    await page.route(
                        "**/location-change-requests/",
                        (route) => {
                            if (route.request().method() !== "POST")
                                return route.fallback();
                            sent.push(route.request().postDataJSON());
                            return route.fulfill({
                                status: 400,
                                json: errorBody(
                                    "invalid_request",
                                    "Please try again.",
                                ),
                            });
                        },
                    );
                    await page.goto(
                        "/app/w/1/plants/11/settings/?view=configuration",
                    );
                    await page
                        .getByRole("button", {
                            name: text.requestChange,
                            exact: true,
                        })
                        .click();
                    const latitude = page.getByLabel(text.latitude);
                    const longitude = page.getByLabel(text.longitude);
                    await expect(latitude).toHaveAttribute(
                        "inputmode",
                        "decimal",
                    );
                    await expect(longitude).toHaveAttribute(
                        "inputmode",
                        "decimal",
                    );
                    await expect(latitude).toHaveValue(
                        language === "en" ? "36.9000" : "36,9000",
                    );
                    await expect(longitude).toHaveValue(
                        language === "en" ? "30.7000" : "30,7000",
                    );
                    await enter(latitude, "41,0082", entry);
                    await enter(longitude, "17,5", entry);
                    await page
                        .getByRole("button", { name: text.submitRequest })
                        .click();
                    await expect.poll(() => sent.length).toBe(1);
                    expect(sent[0]).toMatchObject({
                        latitude: 41.0082,
                        longitude: 17.5,
                    });
                });
            }
        });

async function expectEqualCoordinateCaret(page: Page) {
    const latitude = page.getByLabel("Latitude (°)");
    const longitude = page.getByLabel("Longitude (°)");
    await latitude.fill("41.0082");
    await longitude.fill("");
    await latitude.evaluate((element: HTMLInputElement) =>
        element.setSelectionRange(2, 2),
    );
    expect(await paste(latitude, "41.0082, 28.9784")).toBe(true);
    await expect(longitude).toHaveValue("28.9784");
    await expect(latitude).toHaveValue("41.0082");
    expect(
        await latitude.evaluate((element: HTMLInputElement) => [
            element.selectionStart,
            element.selectionEnd,
        ]),
    ).toEqual([2, 2]);
}

// A pair pasted as the form's first edit makes a shell destination ask; Stay keeps both figures.
async function expectPastedPairKept(page: Page) {
    const latitude = page.getByLabel("Latitude (°)");
    await latitude.focus();
    expect(await paste(latitude, "41.0082, 28.9784")).toBe(true);
    const asked = new Promise<string>((resolve) =>
        page.once("dialog", (dialog) => {
            resolve(dialog.type());
            void dialog.dismiss();
        }),
    );
    await page.getByRole("button", { name: "Account", exact: true }).click();
    expect(await asked).toBe("beforeunload");
    await expect(latitude).toHaveValue("41.0082");
    await expect(page.getByLabel("Longitude (°)")).toHaveValue("28.9784");
}

const coordinateErrors = {
    en: [
        "Enter a latitude from -90 to 90, such as 41.0082.",
        "Enter a longitude from -180 to 180, such as 28.9784.",
    ],
    tr: [
        "-90 ile 90 arasında bir enlem girin. Örnek: 41,0082.",
        "-180 ile 180 arasında bir boylam girin. Örnek: 28,9784.",
    ],
} as const;

for (const screen of ["wizard", "location request"] as const) {
    for (const language of ["en", "tr"] as const) {
        test(`coordinate paste and typing work in the ${screen} in ${language}`, async ({
            page,
            baseURL,
        }) => {
            if (language === "tr")
                await page.setViewportSize({ width: 390, height: 844 });
            await mockApi(page, { empty: screen === "wizard" });
            await page.context().addCookies([
                {
                    name: "pyracast_language",
                    value: language,
                    url: baseURL!,
                },
            ]);
            const text = labels[language];
            if (screen === "wizard") {
                await page.goto("/app/");
                await page
                    .getByRole("button", { name: text.addPlant, exact: true })
                    .click();
                await page
                    .getByRole("button", { name: text.manual, exact: true })
                    .click();
            } else {
                await page.goto(
                    "/app/w/1/plants/11/settings/?view=configuration",
                );
                await page
                    .getByRole("button", {
                        name: text.requestChange,
                        exact: true,
                    })
                    .click();
            }
            const latitude = page.getByLabel(text.latitude);
            const longitude = page.getByLabel(text.longitude);
            const decimal = language === "en" ? "." : ",";
            if (language === "en") {
                await expectPastedPairKept(page);
                await expectEqualCoordinateCaret(page);
            }
            await expectCoordinatePastes(
                latitude,
                longitude,
                decimal,
                coordinateErrors[language],
            );
            await expectCoordinateTyping(latitude, decimal);
            await expectCoordinateTyping(longitude, decimal);
            await expect(
                longitude
                    .locator("..")
                    .getByText(coordinateErrors[language][1], { exact: true }),
            ).toBeHidden();
        });
    }
}

for (const [edit, verify] of [
    ["composition", expectCoordinateComposition],
    ["drop", expectCoordinateDrop],
    ["replacement", expectCoordinateReplacement],
] as const) {
    test(`coordinate ${edit} preserves the last accepted draft and selection`, async ({
        page,
    }) => {
        await mockApi(page, { empty: true });
        await openWizard(page);
        await verify(page.getByLabel("Latitude (°)"));
        if (edit === "composition") {
            await expect(
                page.getByRole("link", { name: "See on the map", exact: true }),
            ).toHaveAttribute(
                "href",
                "https://www.openstreetmap.org/?mlat=41.0082&mlon=31#map=16/41.0082/31",
            );
        }
    });
}

test("a refused paste leaves the existing coordinate valid, announces the error and clears on blur", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await openWizard(page);
    const longitude = page.getByLabel("Longitude (°)");
    const message = longitude
        .locator("..")
        .getByText(coordinateErrors.en[1], { exact: true });
    await longitude.selectText();
    expect(await paste(longitude, "1,234.5")).toBe(true);
    await expect(longitude).toHaveValue("31");
    await expect(longitude).toHaveAccessibleDescription(coordinateErrors.en[1]);
    await expect(page.locator("[data-live-region]")).toHaveText(
        coordinateErrors.en[1],
    );
    await expect(message).toBeVisible();
    await expect.soft(longitude).not.toHaveAttribute("aria-invalid", "true");
    await longitude.press("Tab");
    await expect(message).toBeHidden();
    await expect(longitude).not.toHaveAttribute("aria-describedby");
    await expect(longitude).toHaveAttribute("title", coordinateErrors.en[1]);
});

test("a refused paste leaves the server's location error visible", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const serverError = "This location needs a new survey.";
    await page.route("**/sites/location-check/", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody("invalid_request", serverError, {
                fields: { latitude: serverError },
            }),
        }),
    );
    await openWizard(page);
    const latitude = page.getByLabel("Latitude (°)");
    const messages = latitude.locator("..");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(
        messages.getByText(serverError, { exact: true }),
    ).toBeVisible();
    await latitude.focus();
    expect(await paste(latitude, "letters")).toBe(true);
    await expect(
        messages.getByText(coordinateErrors.en[0], { exact: true }),
    ).toBeVisible();
    await expect(
        messages.getByText(serverError, { exact: true }),
    ).toBeVisible();
    await expect(latitude).toHaveAccessibleDescription(new RegExp(serverError));
    await expect(latitude).toHaveAttribute("aria-invalid", "true");
    await latitude.press("Tab");
    await expect(
        messages.getByText(coordinateErrors.en[0], { exact: true }),
    ).toBeHidden();
    await expect(
        messages.getByText(serverError, { exact: true }),
    ).toBeVisible();
});

test("the Turkish paste error fits a 390px screen", async ({
    page,
    baseURL,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page, { empty: true });
    await page
        .context()
        .addCookies([
            { name: "pyracast_language", value: "tr", url: baseURL! },
        ]);
    await page.goto("/app/");
    await page
        .getByRole("button", { name: labels.tr.addPlant, exact: true })
        .click();
    await page
        .getByRole("button", { name: labels.tr.manual, exact: true })
        .click();
    const longitude = page.getByLabel(labels.tr.longitude);
    await longitude.focus();
    expect(await paste(longitude, "letters")).toBe(true);
    await expect
        .soft(
            longitude
                .locator("..")
                .getByText(coordinateErrors.tr[1], { exact: true }),
        )
        .toBeVisible();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(390);
});

test("a thousands-formatted paste leaves an empty latitude and cannot advance the wizard", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await openWizard(page);
    const latitude = page.getByLabel("Latitude (°)");
    await latitude.fill("");
    await latitude.focus();
    expect(await paste(latitude, "1,234.5")).toBe(true);
    await expect(latitude).toHaveValue("");
    await expect(latitude).toHaveAccessibleDescription(/Enter a latitude/);
    await expect(latitude).toHaveAttribute("aria-invalid", "true");
    await expect(page.getByLabel("Longitude (°)")).toHaveValue("31");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(latitude).toBeFocused();
    await expect(page.getByText("Step 1 of 5")).toBeVisible();
});

test("a submit refused without a field to go to moves focus to its message", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "POST"
            ? route.fulfill({
                  status: 503,
                  json: errorBody(
                      "busy",
                      "This could not be saved right now. Try again in a moment.",
                  ),
              })
            : route.fallback(),
    );
    await openWizard(page);
    await fillNewDeclaration(page);
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "This could not be saved right now." }),
    ).toBeFocused();
});

test("a refused field whose message repeats the general message shows it once", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "POST"
            ? route.fulfill({
                  status: 400,
                  json: errorBody(
                      "invalid_request",
                      "The serial number is unknown.",
                      {
                          fields: {
                              "plant.serial": "The serial number is unknown.",
                          },
                      },
                  ),
              })
            : route.fallback(),
    );
    await openWizard(page);
    await fillNewDeclaration(page);
    await page.getByRole("button", { name: "Send for approval" }).click();
    const alert = page
        .getByRole("alert")
        .filter({ hasText: "The serial number is unknown." });
    await expect(alert).toBeFocused();
    await expect(alert.getByText("The serial number is unknown.")).toHaveCount(
        1,
    );
});

test("a failed restore in the wizard returns focus to the restore button", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/api/tenants/1/trash/regions/", (route) =>
        route.fulfill({
            json: paged([binned(15, "Old plant", "2026-11-10T12:00:00Z")]),
        }),
    );
    await page.route("**/api/tenants/1/regions/15/restore/", (route) =>
        route.fulfill({
            status: 503,
            json: errorBody(
                "busy",
                "This could not be saved right now. Try again in a moment.",
            ),
        }),
    );
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const offer = page.getByRole("group", {
        name: "Old plant deleted.",
    });
    const restore = offer.getByRole("button", { name: "Restore Old plant" });
    await restore.click();
    await expect(offer.getByRole("alert")).toContainText(
        "This could not be saved right now.",
    );
    await expect(restore).toBeFocused();
});

test("a viewer opening a suspended location without a plant sees that its forecasts are stopped", async ({
    page,
}) => {
    await mockApi(page);
    await asViewer(page);
    await sites(page, [
        {
            ...location,
            status: "suspended",
            attention: "suspended",
            edit_blocked_reason: "suspended",
        },
    ]);
    await page.goto("/app/");
    await page.getByRole("link", { name: /North location/ }).click();
    await expect(
        page.getByText(
            "Forecasts for this plant are stopped. Write to Pyracast: info@pyracast.app",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        page.getByText(roleWords.en.unfinished, { exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByText(
            "The plant is suspended, so its technical details cannot be changed. Write to Pyracast: info@pyracast.app",
            { exact: true },
        ),
    ).toHaveCount(0);
});

test("an out-of-range coordinate stays on the location step and says which numbers it takes", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await openWizard(page);
    const latitude = page.getByLabel("Latitude (°)");
    await enter(latitude, "90.1", "typed");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(latitude).toBeFocused();
    expect(
        await latitude.evaluate(
            (element: HTMLInputElement) => element.validity.patternMismatch,
        ),
    ).toBe(true);
    await expect(latitude).toHaveAttribute("title", coordinateErrors.en[0]);
    await expect(page.getByText("Step 1 of 5")).toBeVisible();
});

test("a viewer sees the current location without coordinate editors", async ({
    page,
}) => {
    await mockApi(page);
    await asViewer(page);
    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    await expect(page.getByText("36.9°, 30.7°")).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Change", exact: true }),
    ).toHaveCount(0);
    await expect(page.getByLabel("Latitude (°)")).toHaveCount(0);
    await expect(page.getByLabel("Longitude (°)")).toHaveCount(0);
});

test("registration names the workspace and refreshes a failed restore offer", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    let failed = false;
    const row = binned(15, "Old plant", "2026-11-10T12:00:00Z");
    await page.route("**/trash/regions/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...row,
                    ...(failed
                        ? {
                              purge_after: "2027-02-08T12:00:00Z",
                              restore_blocker: "location_already_exists",
                          }
                        : {}),
                },
                { ...row, id: 16, latitude: 42 },
            ]),
        }),
    );
    await page.route("**/regions/15/restore/", (route) => {
        failed = true;
        return route.fulfill({
            status: 503,
            json: errorBody("busy", "Try again."),
        });
    });
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const offer = page
        .getByRole("group")
        .filter({ hasText: "Old plant" })
        .last();
    await expect(offer).toContainText("Old plant (#15) deleted.");
    await expect(offer).toContainText(/Permanent deletion:.*2026/);
    await offer.getByRole("button", { name: /Restore/ }).click();
    await expect(offer).toContainText(/Permanent deletion:.*2027/);
    await expect(offer).toContainText(/another plant|another location/i);
    await expect(offer.getByRole("button", { name: /Restore/ })).toHaveCount(0);
});

test("registration offers no new plant at an occupied location after a restore refusal", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const row = binned(15, "Old plant", "2026-11-10T12:00:00Z");
    let occupied = false;
    await page.route("**/trash/regions/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...row,
                    restore_blocker: occupied
                        ? "location_already_exists"
                        : null,
                },
            ]),
        }),
    );
    await page.route("**/regions/15/restore/", (route) => {
        occupied = true;
        return route.fulfill({
            status: 409,
            json: errorBody("location_already_exists", "Occupied."),
        });
    });
    await openWizard(page);
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const offer = page.getByRole("group", { name: /Old plant/ });
    await offer.getByRole("button", { name: "Restore Old plant" }).click();
    await expect(offer.getByRole("alert")).toContainText(/another plant/i);
    await expect(offer.getByRole("button")).toHaveCount(0);
    await expect(offer).not.toContainText("Restoring a plant");
});

for (const language of ["en", "tr"] as const) {
    test(`map URL paste and map verification link work in manual onboarding in ${language}`, async ({
        page,
        baseURL,
    }) => {
        const text = labels[language];
        const decimal = language === "en" ? "." : ",";
        const mapLinkName =
            language === "tr" ? "Haritada gör" : "See on the map";
        await mockApi(page, { empty: true });
        await page
            .context()
            .addCookies([
                { name: "pyracast_language", value: language, url: baseURL! },
            ]);
        await page.goto("/app/");
        await page
            .getByRole("button", { name: text.addPlant, exact: true })
            .click();
        await page
            .getByRole("button", { name: text.manual, exact: true })
            .click();

        const latitude = page.getByLabel(text.latitude);
        const longitude = page.getByLabel(text.longitude);
        const mapLink = page.getByRole("link", {
            name: mapLinkName,
            exact: true,
        });
        await expect(latitude).toBeVisible();
        await expect(mapLink).toBeHidden();

        await latitude.fill(`39${decimal}0938`);
        await expect(mapLink).toBeHidden();

        expect(
            await paste(
                latitude,
                "https://www.google.com/maps/place/Karap%C4%B1nar+GES/@37.7851,33.5891,14z/data=!3m1!4b1!4m6!3m5!1s0x1!8m2!3d37.7912345!4d33.5912345!16s%2Fg%2F11c",
            ),
        ).toBe(true);
        await expect(latitude).toHaveValue(`37${decimal}791235`);
        await expect(longitude).toHaveValue(`33${decimal}591235`);
        await expect(mapLink).toBeVisible();
        await expect(mapLink).toHaveAttribute(
            "href",
            "https://www.openstreetmap.org/?mlat=37.791235&mlon=33.591235#map=16/37.791235/33.591235",
        );
        await expect(mapLink).toHaveAttribute("target", "_blank");
        await expect(mapLink).toHaveAttribute("rel", "noopener noreferrer");

        await latitude.fill("91");
        await expect(mapLink).toBeHidden();

        expect(
            await paste(
                longitude,
                "https://www.openstreetmap.org/?mlat=39.0938&mlon=37.3327#map=14/39.1200/37.4000",
            ),
        ).toBe(true);
        await expect(latitude).toHaveValue(`39${decimal}0938`);
        await expect(longitude).toHaveValue(`37${decimal}3327`);
        await expect(mapLink).toHaveAttribute(
            "href",
            "https://www.openstreetmap.org/?mlat=39.0938&mlon=37.3327#map=16/39.0938/37.3327",
        );

        expect(
            await paste(latitude, "https://example.com/@41.0082,28.9784,15z"),
        ).toBe(true);
        await expect(latitude).toHaveValue(`39${decimal}0938`);
        await expect(longitude).toHaveValue(`37${decimal}3327`);
    });

    test(`map URL paste and map verification link work in location settings in ${language}`, async ({
        page,
        baseURL,
    }) => {
        const text = labels[language];
        const decimal = language === "en" ? "." : ",";
        const mapLinkName =
            language === "tr" ? "Haritada gör" : "See on the map";
        await mockApi(page, { empty: false });
        await page
            .context()
            .addCookies([
                { name: "pyracast_language", value: language, url: baseURL! },
            ]);
        await page.goto("/app/w/1/plants/11/settings/?view=configuration");
        await page
            .getByRole("button", { name: text.requestChange, exact: true })
            .click();

        const settingsLat = page.getByLabel(text.latitude);
        const settingsLon = page.getByLabel(text.longitude);
        const settingsMapLink = page.getByRole("link", {
            name: mapLinkName,
            exact: true,
        });
        await expect(settingsMapLink).toBeVisible();
        await expect(settingsMapLink).toHaveAttribute(
            "href",
            "https://www.openstreetmap.org/?mlat=36.9&mlon=30.7#map=16/36.9/30.7",
        );
        await expect(settingsMapLink).toHaveAttribute("target", "_blank");
        await expect(settingsMapLink).toHaveAttribute(
            "rel",
            "noopener noreferrer",
        );

        expect(
            await paste(
                settingsLat,
                "https://maps.google.com/?q=38.4237,27.1428",
            ),
        ).toBe(true);
        await expect(settingsLat).toHaveValue(`38${decimal}4237`);
        await expect(settingsLon).toHaveValue(`27${decimal}1428`);
        await expect(settingsMapLink).toHaveAttribute(
            "href",
            "https://www.openstreetmap.org/?mlat=38.4237&mlon=27.1428#map=16/38.4237/27.1428",
        );

        await settingsLon.fill("");
        await expect(settingsMapLink).toBeHidden();
        await settingsLon.fill(`27${decimal}5`);
        await expect(settingsMapLink).toHaveAttribute(
            "href",
            "https://www.openstreetmap.org/?mlat=38.4237&mlon=27.5#map=16/38.4237/27.5",
        );
    });
}

test("pasting Google Maps and OpenStreetMap URL variants validates every format in the browser", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await openWizard(page);
    const latitude = page.getByLabel("Latitude (°)");
    const longitude = page.getByLabel("Longitude (°)");
    const mapLink = page.getByRole("link", {
        name: "See on the map",
        exact: true,
    });

    const validCases: readonly [string, string, string][] = [
        ["https://google.com/maps/@39.0938,37.3327,15z", "39.0938", "37.3327"],
        [
            "https://www.google.com/maps/@-33.8688,151.2093",
            "-33.8688",
            "151.2093",
        ],
        [
            "https://www.google.com/maps/@39.0938,37.3327,3a,75y,90h/data=!3m1",
            "39.0938",
            "37.3327",
        ],
        [
            "https://www.google.com/maps/place/@cafe/@38.1,34.2,1200m/data=!1d500!3d!3d38.1!2m1",
            "38.1",
            "34.2",
        ],
        ["https://www.google.com/maps/@38.2,34.3,14z/data=!3d", "38.2", "34.3"],
        [
            "https://www.google.com/maps/place/Test/data=!3m1/data=!8m2!3d37.79!4d33.59",
            "37.79",
            "33.59",
        ],
        [
            "https://www.google.com/maps/place/Test/data=%E0%A4%A!3d37.8!4d33.6",
            "37.8",
            "33.6",
        ],
        [
            "https://www.google.com/maps/@37.7851,33.5891,14z?data=%213d39.1%214d37.2",
            "39.1",
            "37.2",
        ],
        [
            "https://www.google.com/maps/@37.7851,33.5891,14z?data=!3m1",
            "37.7851",
            "33.5891",
        ],
        ["https://www.google.com/maps?q=39.2,37.3", "39.2", "37.3"],
        ["https://maps.google.de/maps?q=loc:52.52,13.405", "52.52", "13.405"],
        [
            "https://www.google.com/maps/search/?api=1&query=38.4237%2C27.1428",
            "38.4237",
            "27.1428",
        ],
        [
            "https://www.google.com/maps?q=Karapinar+GES&ll=37.78,33.58",
            "37.78",
            "33.58",
        ],
        [
            "https://www.google.com/maps/@37.7,33.5,14z?q=Konya,+Turkey",
            "37.7",
            "33.5",
        ],
        ["https://www.google.com/maps/@37.6,33.4,14z?q=a,b,c", "37.6", "33.4"],
        ["https://maps.google.com/@39.3,37.4,15z", "39.3", "37.4"],
        [
            "https://www.openstreetmap.org/#map=16/39.4/37.5&layers=N",
            "39.4",
            "37.5",
        ],
        [
            "https://www.openstreetmap.org/search#map=16/39.5/37.6",
            "39.5",
            "37.6",
        ],
        [
            "https://www.openstreetmap.org/directions#map=16/39.6/37.7",
            "39.6",
            "37.7",
        ],
        [
            "https://www.openstreetmap.org/query#map=16/39.7/37.8",
            "39.7",
            "37.8",
        ],
        [
            "https://www.openstreetmap.org/node/12345#map=19/39.8/37.9",
            "39.8",
            "37.9",
        ],
    ];

    for (const [url, expectedLat, expectedLon] of validCases) {
        expect(await paste(latitude, url), url).toBe(true);
        await expect(latitude, url).toHaveValue(expectedLat);
        await expect(longitude, url).toHaveValue(expectedLon);
        await expect(mapLink, url).toHaveAttribute(
            "href",
            `https://www.openstreetmap.org/?mlat=${expectedLat}&mlon=${expectedLon}#map=16/${expectedLat}/${expectedLon}`,
        );
    }

    const invalidCases: readonly string[] = [
        "https://maps.google.com/?q=3\t9,37",
        "https://maps.google.com/?q=3\u007f9,37",
        "https://[::1",
        "https://user@maps.google.com/?q=39,37",
        "https://maps.google.com:8443/?q=39,37",
        "https://evil.google.com/maps/@39,37,15z",
        "https://maps.app.goo.gl/abc",
        "https://maps.google.zz/?q=39,37",
        "https://maps.google.com/search?q=39,37",
        "https://www.google.com/search?q=39,37",
        "https://www.google.com/maps/@39,37,notzoom",
        "https://www.google.com/maps/@37.78,33.58,14z?q=95,33.59",
        "https://www.google.com/maps/@37.78,33.58,14z?q=loc:bad",
        "https://www.google.com/maps/@37.78,33.58,14z?q=loc:1,2,3",
        "https://www.google.com/maps/@37.78,33.58,14z?q=loc:95,33",
        "https://maps.google.com/?q=39,181",
        "https://maps.google.com/?ll=invalid",
        "https://www.openstreetmap.org/login?mlat=39&mlon=37",
        "https://www.openstreetmap.org/?mlat=39,1&mlon=37",
        "https://www.openstreetmap.org/?mlat=39%201&mlon=37",
        "https://www.openstreetmap.org/?mlat=39",
        "https://www.openstreetmap.org/?mlon=37",
        "https://www.openstreetmap.org/",
        "https://www.openstreetmap.org/#layers=N",
        "https://www.openstreetmap.org/#map=16",
        "https://www.openstreetmap.org/#map=16/39",
        "https://www.openstreetmap.org/#map=16/39/37/extra",
        "https://www.openstreetmap.org/#map=abc/39/37",
        "https://example.com/@39,37,15z",
    ];

    for (const url of invalidCases) {
        expect(await paste(latitude, url), url).toBe(true);
        await expect(latitude, url).toHaveValue("39.8");
        await expect(longitude, url).toHaveValue("37.9");
    }

    await longitude.fill("181");
    await expect(mapLink).toBeHidden();
});
