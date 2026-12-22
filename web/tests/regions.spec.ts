import type { Page } from "@playwright/test";
import { test, expect } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { paste } from "./support/coordinate-pastes";
import { answer, mockApi, paged, plant, region } from "./support/workspace";
import { errorBody } from "./support/errors";

test("renames a plant without changing its location", async ({ page }) => {
    await mockApi(page);
    let current = plant;
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ json: paged([{ ...region, plant: current }]) }),
    );
    await page.route(
        "**/api/tenants/1/regions/11/plants/21/",
        async (route) => {
            expect(route.request().method()).toBe("PUT");
            expect(route.request().headers()["x-csrftoken"]).toBe(
                "signed-token",
            );
            const payload = route.request().postDataJSON();
            expect(payload).toMatchObject({
                name: "New name",
                production_start: "2026-01-01",
            });
            expect(payload).not.toHaveProperty("eic");
            current = { ...plant, name: "New name", parameters_revision: 2 };
            await route.fulfill({ json: current });
        },
    );
    await page.goto("/app/");
    await page.getByRole("button", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page.getByLabel("Plant name").fill("New name");
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect(page.getByRole("heading", { name: "New name" })).toBeVisible();
    await expect(
        page.getByText("Location 36.9\u00b0, 30.7\u00b0", {
            exact: true,
        }),
    ).toBeVisible();
    await page.getByRole("button", { name: "All plants" }).click();
    await expect(page.getByRole("button", { name: /New name/ })).toBeVisible();
});

test("requests a location change and preserves the current location", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    let pending = false;
    let fail = true;
    await page.route("**/location-change-requests/", async (route) => {
        if (route.request().method() === "POST") {
            expect(route.request().headers()["x-csrftoken"]).toBe(
                "signed-token",
            );
            expect(route.request().postDataJSON()).toEqual({
                latitude: 37,
                longitude: 31,
                reason: "Move",
                expected_revision: 1,
            });
            if (fail) {
                fail = false;
                await route.fulfill({
                    status: 400,
                    json: errorBody("invalid_request", "Please try again."),
                });
                return;
            }
            pending = true;
        }
        const item = {
            id: 1,
            base_revision: 1,
            latitude: 37,
            longitude: 31,
            timezone: "Europe/Istanbul",
            reason: "Move",
            status: "pending",
            created_at: "2026-01-01T00:00:00Z",
            reviewed_at: null,
            decision_reason: "",
        };
        await route.fulfill({
            json:
                route.request().method() === "POST"
                    ? item
                    : paged(pending ? [item] : []),
        });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page.getByRole("button", { name: "Change", exact: true }).click();
    await page.getByLabel("Latitude (°)").fill("37");
    await page.getByLabel("Longitude (°)").fill("31");
    await page.getByLabel("Reason (optional)").fill("Move");
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText("Please try again.")).toBeVisible();
    await expect(page.getByLabel("Latitude (°)")).toHaveValue("37");
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText("Requested location: 37°, 31°")).toBeVisible();
    await expect(page.getByText("Location 36.9°, 30.7°")).toBeVisible();
    await expect(page.getByText("In review", { exact: true })).toBeVisible();
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
        ),
    ).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("a failed reload after a location request keeps the form until a retry shows the request", async ({
    page,
}) => {
    await mockApi(page);
    let pending = false;
    let unavailable = false;
    const item = {
        id: 1,
        base_revision: 1,
        latitude: 37,
        longitude: 31,
        timezone: "Europe/Istanbul",
        reason: "Move",
        status: "pending",
        created_at: "2026-01-01T00:00:00Z",
        reviewed_at: null,
        decision_reason: "",
    };
    await page.route("**/location-change-requests/", async (route) => {
        if (route.request().method() === "POST") {
            pending = true;
            unavailable = true;
            return route.fulfill({ json: item });
        }
        if (unavailable)
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Location service is busy."),
            });
        return route.fulfill({ json: paged(pending ? [item] : []) });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page.getByRole("button", { name: "Change", exact: true }).click();
    await page.getByLabel("Latitude (°)").fill("37");
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    const notice = page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(notice).toContainText("Location service is busy.");
    await expect(page.getByLabel("Latitude (°)")).toHaveValue("37");
    unavailable = false;
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(notice).toHaveCount(0);
    await expect(page.getByText("Requested location: 37°, 31°")).toBeVisible();
});

const pendingRequest = {
    id: 1,
    base_revision: 1,
    latitude: 37,
    longitude: 31,
    timezone: "Europe/Istanbul",
    reason: "Move",
    status: "pending",
    created_at: "2026-01-01T00:00:00Z",
    reviewed_at: null,
    decision_reason: "",
};

async function openLocationSettings(page: Page) {
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
}

test("withdraws a pending location request and offers the form again", async ({
    page,
}) => {
    await mockApi(page);
    let rows: object[] = [pendingRequest];
    await page.route(
        "**/location-change-requests/1/withdraw/",
        async (route) => {
            expect(route.request().method()).toBe("POST");
            const withdrawn = {
                ...pendingRequest,
                status: "withdrawn",
                reviewed_at: "2026-01-02T00:00:00Z",
            };
            rows = [withdrawn];
            await route.fulfill({ json: withdrawn });
        },
    );
    await page.route("**/location-change-requests/", (route) =>
        route.fulfill({ json: paged(rows) }),
    );
    await openLocationSettings(page);
    await expect(page.getByText("Requested location: 37°, 31°")).toBeVisible();
    await page.getByRole("button", { name: "Withdraw", exact: true }).click();
    await expect(page.getByText("Requested location: 37°, 31°")).toHaveCount(0);
    await page.getByRole("button", { name: "Change", exact: true }).click();
    await expect(
        page.getByRole("button", { name: "Send for approval", exact: true }),
    ).toBeVisible();
});

test("a direct move of a never-approved plant refills the form with the stored location", async ({
    page,
}) => {
    await mockApi(page);
    let current = region;
    let rows: object[] = [];
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ json: paged([{ ...current, plant }]) }),
    );
    await page.route("**/location-change-requests/", async (route) => {
        if (route.request().method() !== "POST")
            return route.fulfill({ json: paged(rows) });
        const moved = {
            ...pendingRequest,
            latitude: 37.123457,
            reason: "",
            status: "approved",
            reviewed_at: "2026-01-02T00:00:00Z",
        };
        current = { ...region, latitude: 37.123457, revision: 2 };
        rows = [moved];
        await route.fulfill({ status: 201, json: moved });
    });
    await openLocationSettings(page);
    await page.getByRole("button", { name: "Change", exact: true }).click();
    const latitude = page.getByLabel("Latitude (°)");
    await latitude.selectText();
    expect(await paste(latitude, "37.1234567")).toBe(true);
    await page.getByLabel("Reason (optional)").fill("Survey");
    const posted = page.waitForRequest(
        (request) =>
            request.method() === "POST" &&
            request.url().endsWith("/location-change-requests/"),
    );
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    expect((await posted).postDataJSON()).toMatchObject({
        latitude: 37.123457,
        longitude: 30.7,
    });
    await expect(page.getByText("Location 37.123457°, 30.7°")).toBeVisible();
    await page.getByRole("button", { name: "Change", exact: true }).click();
    await expect(page.getByLabel("Latitude (°)")).toHaveValue("37.123457");
    await expect(page.getByLabel("Reason (optional)")).toHaveValue("");
});

const stoppedForecasts = [
    {
        status: "pending",
        configuration: plant.current_configuration,
        stopped: true,
    },
    {
        status: "approved",
        configuration: plant.current_configuration,
        stopped: false,
    },
    { status: "pending", configuration: null, stopped: false },
] as const;

for (const item of stoppedForecasts)
    test(`an approved location change says forecasts stop only while they are stopped: ${item.status} plant${item.configuration ? "" : " never approved"}`, async ({
        page,
    }) => {
        await mockApi(page);
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        status: item.status,
                        plant: {
                            ...plant,
                            current_configuration: item.configuration,
                        },
                        reminder: null,
                    },
                ]),
            }),
        );
        await page.route("**/location-change-requests/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...pendingRequest,
                        status: "approved",
                        reviewed_at: "2026-01-03T00:00:00Z",
                    },
                ]),
            }),
        );
        await openLocationSettings(page);
        await expect(
            page.getByText(
                "Forecasts stop until Pyracast approves the plant at its new location.",
            ),
        ).toHaveCount(item.stopped ? 1 : 0);
        await page.getByRole("button", { name: "Change", exact: true }).click();
        await expect(
            page.getByText(
                "Forecasts continue here while the request waits; once the move is approved, the plant returns to review at the new location.",
            ),
        ).toBeVisible();
    });

test("shows the operator's decision and note on a rejected location request", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/location-change-requests/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...pendingRequest,
                    id: 2,
                    status: "rejected",
                    reviewed_at: "2026-01-03T00:00:00Z",
                    decision_reason:
                        "Coordinates are outside the plant boundary",
                },
            ]),
        }),
    );
    await openLocationSettings(page);
    await expect(
        page.getByText("Location change rejected on 3 Jan 2026.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByText("Note: Coordinates are outside the plant boundary"),
    ).toBeVisible();
});

test("a rejected plant shows its reason and is sent for approval again", async ({
    page,
}) => {
    await mockApi(page);
    const rejected = answer("RegionOutput", {
        ...region,
        status: "rejected",
        reviewed_at: "2026-11-20T09:15:00Z",
        review_reason: "The declared capacity does not match the licence.",
    });
    let current = answer("SiteOutput", { ...rejected, plant });
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer("PaginatedSiteOutputList", paged([current])),
        }),
    );
    await page.route("**/api/tenants/1/regions/11/resubmit/", async (route) => {
        expect(route.request().method()).toBe("POST");
        expect(route.request().postDataJSON()).toEqual({
            expected_revision: 1,
        });
        current = { ...current, status: "pending" };
        await route.fulfill({
            json: answer("RegionOutput", { ...rejected, status: "pending" }),
        });
    });
    await page.goto("/app/");
    await page.getByRole("button", { name: /East array/ }).click();

    const notice = page.getByRole("status").filter({
        hasText:
            "Pyracast did not approve this plant: The declared capacity does not match the licence. Correct it and send it for approval again.",
    });
    await notice
        .getByRole("button", { name: "Send for approval again" })
        .click();

    await expect(
        page.locator(".plant-identity .tag", { hasText: "In review" }),
    ).toBeVisible();
    await expect(
        page.getByText("Pyracast did not approve this plant:", {
            exact: false,
        }),
    ).toHaveCount(0);
});

test("collapsing the location form keeps draft and leave guard and disables toggle while submitting", async ({
    page,
}) => {
    await mockApi(page);
    let releaseSubmit!: () => void;
    const submitReached = new Promise<void>((resolve) => {
        let pending = false;
        void page.route("**/location-change-requests/", async (route) => {
            if (route.request().method() === "POST") {
                resolve();
                await new Promise<void>((done) => {
                    releaseSubmit = done;
                });
                pending = true;
                return route.fulfill({ json: pendingRequest });
            }
            return route.fulfill({
                json: paged(pending ? [pendingRequest] : []),
            });
        });
    });

    await openLocationSettings(page);
    const locationSection = page.getByRole("region", {
        name: "Location",
        exact: true,
    });
    await expect(
        locationSection.getByRole("heading", { name: "Location", exact: true }),
    ).toHaveClass(/sr-only/);

    const toggle = locationSection.getByRole("button", {
        name: "Change",
        exact: true,
    });
    await expect(locationSection.getByLabel("Latitude (°)")).toHaveCount(0);
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await page.getByLabel("Latitude (°)").fill("37.25");
    await page.getByLabel("Reason (optional)").fill("Moved fence");

    // Collapsing keeps draft, reason and leave guard mounted.
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(page.getByLabel("Latitude (°)")).toBeHidden();
    const dialogType = new Promise<string>((resolve) => {
        page.once("dialog", (dialog) => {
            resolve(dialog.type());
            void dialog.dismiss();
        });
    });
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    expect(await dialogType).toBe("beforeunload");
    await expect(page).toHaveURL(/\/settings\/\?view=configuration$/);

    await toggle.click();
    await expect(page.getByLabel("Latitude (°)")).toHaveValue("37.25");
    await expect(page.getByLabel("Reason (optional)")).toHaveValue(
        "Moved fence",
    );

    // While submitting, the toggle is disabled and cannot collapse or discard the request.
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await submitReached;
    await expect(toggle).toBeDisabled();
    releaseSubmit();
    await expect(page.getByText("Requested location: 37°, 31°")).toBeVisible();
});
