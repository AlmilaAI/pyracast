import { errorBody } from "./support/errors";
import { expect, test } from "./support/test";
import {
    answer,
    firstAccount,
    mockApi,
    sessionIdentity,
} from "./support/workspace";

for (const language of ["tr", "en"] as const) {
    test(`snow clearing can be corrected and reset in ${language}`, async ({
        page,
    }) => {
        await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(firstAccount), language },
            }),
        );
        let declaration: "unknown" | "crew" | null = null;
        let revision = 0;
        let reads = 0;
        await page.route("**/plants/21/snow-clearing/", (route) => {
            const request = route.request();
            if (request.method() === "PUT") {
                const data = request.postDataJSON();
                expect(data.version).toBe(`21.0.${revision}`);
                declaration = data.declaration;
                revision++;
            } else reads++;
            return route.fulfill({
                json: answer("SnowClearingOutput", {
                    version: `21.0.${revision}`,
                    declaration,
                    evidence: null,
                }),
            });
        });
        const tr = language === "tr";
        const name = tr
            ? "Panellerdeki kar genellikle nasıl temizlenir?"
            : "How is snow usually cleared from the panels?";
        const select = page.getByRole("combobox", { name });
        const panel = page.locator("section.panel").filter({ has: select });
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto("/app/w/1/plants/11/settings/?view=configuration");
            await expect(select).toHaveValue("");
            expect(
                await panel.evaluate((el) => el.scrollWidth <= el.clientWidth),
            ).toBe(true);
            const initialReads = reads;
            for (const value of ["unknown", "crew", ""]) {
                await select.selectOption(value);
                await panel
                    .getByRole("button", {
                        name: tr ? "Kaydet" : "Save",
                        exact: true,
                    })
                    .click();
                await expect(panel.locator(".form-status")).toBeVisible();
                expect(reads).toBe(initialReads);
                expect(declaration).toBe(value || null);
                await expect(select).toHaveValue(value);
            }
        }
    });
}

test("an EIC change replaces a stale answer with current evidence", async ({
    page,
}) => {
    await mockApi(page);
    let connected = false;
    await page.route("**/plants/21/snow-clearing/", (route) => {
        if (route.request().method() === "PUT") {
            connected = true;
            return route.fulfill({
                status: 409,
                json: errorBody(
                    "plant_parameters_changed",
                    "Refresh the plant details.",
                ),
            });
        }
        return route.fulfill({
            json: answer("SnowClearingOutput", {
                version: connected ? "21.1.0" : "21.0.0",
                declaration: null,
                evidence: connected
                    ? {
                          source: "https://example.org/method",
                          as_of: "2026-01-01",
                          practice: "machine",
                      }
                    : null,
            }),
        });
    });
    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    const select = page.locator('select[name="declaration"]');
    const panel = page.locator("section.panel").filter({ has: select });
    const canLeave = () =>
        page.evaluate(() =>
            window.dispatchEvent(
                new Event("beforeunload", { cancelable: true }),
            ),
        );
    await select.selectOption("crew");
    await expect.poll(canLeave).toBe(false);
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByRole("link", { name: /Source \(/ })).toHaveAttribute(
        "href",
        "https://example.org/method",
    );
    await expect(select).toHaveValue("");
    await expect(select.locator("option:checked")).toHaveText(
        "Use published method (Machine or robot)",
    );
    await expect(page.getByText("Refresh the plant details.")).toHaveCount(0);
    await expect(panel.getByRole("alert")).toHaveCount(0);
    await expect.poll(canLeave).toBe(true);
});
