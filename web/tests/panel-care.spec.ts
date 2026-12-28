import type { components } from "../src/lib/schema";
import en from "../messages/en/workspace.json";
import tr from "../messages/tr/workspace.json";
import { errorBody } from "./support/errors";
import { expect, test } from "./support/test";
import { firstAccount, mockApi, sessionIdentity } from "./support/workspace";

for (const language of ["tr", "en"] as const) {
    test(`panel care can be saved, refreshed and cleared in ${language}`, async ({
        page,
    }) => {
        await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(firstAccount), language },
            }),
        );
        let current: components["schemas"]["PanelCare"] = {
            parameters_revision: 1,
            panel_washing: null,
            snow_clearing: null,
        };
        let conflict = false;
        await page.route("**/plants/21/panel-care/", (route) => {
            if (route.request().method() === "PUT") {
                const body = route.request().postDataJSON();
                expect(body.parameters_revision).toBe(
                    current.parameters_revision,
                );
                current = {
                    ...body,
                    parameters_revision: current.parameters_revision + 1,
                };
                if (conflict) {
                    current = {
                        ...current,
                        panel_washing: "robot",
                        snow_clearing: "melt",
                    };
                    return route.fulfill({
                        status: 409,
                        json: errorBody(
                            "plant_parameters_changed",
                            "Refresh the plant details.",
                        ),
                    });
                }
            }
            return route.fulfill({ json: current });
        });
        const { panelCare, save } = (language === "tr" ? tr : en)
            .PlantWorkspace;
        const wash = page.getByRole("combobox", { name: panelCare.washing });
        const snow = page.getByRole("combobox", { name: panelCare.snow });
        const panel = page.locator("section.panel").filter({ has: wash });
        const submit = panel.getByRole("button", { name: save, exact: true });
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto("/app/w/1/plants/11/settings/?view=configuration");
            await expect(wash).toHaveValue("");
            expect(
                await panel.evaluate((el) => el.scrollWidth <= el.clientWidth),
            ).toBe(true);
            await wash.selectOption("tractor");
            await snow.selectOption("tracker");
            await submit.click();
            await expect(panel.locator(".form-status")).toBeVisible();
            expect(current.panel_washing).toBe("tractor");
            expect(current.snow_clearing).toBe("tracker");

            conflict = true;
            await wash.selectOption("rain");
            await submit.click();
            await expect(wash).toHaveValue("robot");
            await expect(snow).toHaveValue("melt");
            await expect(panel.getByRole("alert")).toHaveCount(0);
            conflict = false;
            await wash.selectOption("");
            await snow.selectOption("");
            await submit.click();
            await expect(panel.locator(".form-status")).toBeVisible();
            expect(current.panel_washing).toBeNull();
            expect(current.snow_clearing).toBeNull();
        }
    });
}
