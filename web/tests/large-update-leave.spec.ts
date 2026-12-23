import { expect, test } from "./support/test";
import {
    now,
    openPlant,
    serveOutages,
    serveProduction,
    signIn,
} from "./support/plant-screens";

test.use({ timezoneId: "Europe/Istanbul" });

test("an outage the server asks to confirm still asks before the page is left", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    await serveProduction(page, []);
    await serveOutages(page, []);
    await page.route("**/plants/21/outages/", (route) =>
        route.request().method() === "POST"
            ? route.fulfill({
                  status: 409,
                  json: {
                      code: "outage_update_confirmation_required",
                      message: "Confirmation required.",
                      changed_days: 40,
                      first_date: "2026-10-01",
                      last_date: "2026-11-09",
                  },
              })
            : route.fallback(),
    );
    const asked: string[] = [];
    page.on("dialog", (dialog) => {
        asked.push(dialog.type());
        void dialog.dismiss();
    });
    const asks = () =>
        page.evaluate(() => {
            const leaving = new Event("beforeunload", { cancelable: true });
            window.dispatchEvent(leaving);
            return leaving.defaultPrevented;
        });
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Report outage" });
    await editor
        .getByLabel("Title (optional)", { exact: true })
        .fill("Grid fault");
    await editor.getByLabel("Effect").selectOption("reduced_capacity");
    await editor.getByLabel("Panel capacity still in service (MWp)").fill("4");
    await editor.getByLabel("Started on").fill("2026-10-01");
    expect(await asks()).toBe(true);
    await editor
        .locator("form")
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(
        editor.getByText(/updates the forecasts of 40 days/),
    ).toBeVisible();
    await expect(
        editor.getByLabel("Title (optional)", { exact: true }),
    ).toHaveValue("Grid fault");
    expect.soft(await asks()).toBe(true);
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect.soft.poll(() => asked).toEqual(["beforeunload"]);
    await expect(
        editor.getByLabel("Title (optional)", { exact: true }),
    ).toHaveValue("Grid fault");
});
