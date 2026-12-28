import type { components } from "../src/lib/schema";
import en from "../messages/en/workspace.json";
import tr from "../messages/tr/workspace.json";
import { errorBody } from "./support/errors";
import { expect, test } from "./support/test";
import {
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
} from "./support/workspace";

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
            await expect(panel.getByText(panelCare.conflict)).toBeVisible();
            await expect(wash).toHaveValue("rain");
            await expect(snow).toHaveValue("tracker");
            await expect(submit).toHaveCount(0);
            await panel
                .getByRole("button", { name: panelCare.loadSaved })
                .click();
            await expect(wash).toHaveValue("robot");
            await expect(snow).toHaveValue("melt");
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

test("a name save preserves the care draft and a different saved pair blocks it", async ({
    page,
}) => {
    await mockApi(page);
    let current: components["schemas"]["PanelCare"] = {
        parameters_revision: 1,
        panel_washing: null,
        snow_clearing: null,
    };
    let name = plant.name;
    const writes: components["schemas"]["PanelCare"][] = [];
    await page.route("**/plants/21/", async (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        name = route.request().postDataJSON().name;
        current =
            name === "External care change"
                ? {
                      parameters_revision: 5,
                      panel_washing: "robot",
                      snow_clearing: "melt",
                  }
                : { ...current, parameters_revision: 2 };
        await route.fulfill({
            json: {
                ...plant,
                name,
                parameters_revision: current.parameters_revision,
            },
        });
    });
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        name,
                        parameters_revision: current.parameters_revision,
                    },
                    reminder: null,
                },
            ]),
        }),
    );
    await page.route("**/plants/21/panel-care/", (route) => {
        if (route.request().method() === "PUT") {
            const patch: components["schemas"]["PanelCare"] = route
                .request()
                .postDataJSON();
            writes.push(patch);
            current = {
                ...patch,
                parameters_revision: patch.parameters_revision + 1,
            };
        }
        return route.fulfill({ json: current });
    });
    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    const wash = page.getByRole("combobox", {
        name: en.PlantWorkspace.panelCare.washing,
    });
    const snow = page.getByRole("combobox", {
        name: en.PlantWorkspace.panelCare.snow,
    });
    const submit = page
        .locator("form")
        .filter({ has: wash })
        .getByRole("button", { name: "Save", exact: true });
    const saveName = page.getByRole("button", {
        name: "Save technical details",
        exact: true,
    });
    const technical = page.locator("form").filter({ has: saveName });
    const enterName = async (value: string) => {
        await technical.locator("input[name=name]").fill(value);
        await saveName.click();
        await expect(technical.locator(".form-status")).toBeVisible();
    };

    await wash.selectOption("tractor");
    await snow.selectOption("crew");
    await enterName("New name");
    await expect(wash).toHaveValue("tractor");
    await expect(snow).toHaveValue("crew");
    await expect
        .poll(() =>
            page.evaluate(() =>
                window.dispatchEvent(
                    new Event("beforeunload", { cancelable: true }),
                ),
            ),
        )
        .toBe(false);
    expect(writes).toHaveLength(0);
    await submit.click();
    await expect
        .poll(() => writes)
        .toEqual([
            {
                parameters_revision: 2,
                panel_washing: "tractor",
                snow_clearing: "crew",
            },
        ]);
    await expect(submit).toBeEnabled();

    await wash.selectOption("rain");
    await enterName("External care change");
    await expect(
        page.getByText(en.PlantWorkspace.panelCare.conflict),
    ).toBeVisible();
    await expect(wash).toHaveValue("rain");
    await expect(submit).toHaveCount(0);
    expect(writes).toHaveLength(1);
    await page
        .getByRole("button", { name: en.PlantWorkspace.panelCare.loadSaved })
        .click();
    await expect(wash).toHaveValue("robot");
    await expect(snow).toHaveValue("melt");
});

test("fixed sites can correct a saved tracker answer and cannot select it again", async ({
    page,
}) => {
    await mockApi(page);
    const row = plant.capacity.rows[0]!;
    const array = {
        ...row.arrays[0]!,
        mount: "fixed" as const,
        tilt: 30,
        azimuth: 180,
    };
    const fixed = {
        ...plant,
        parameters: { ...plant.parameters, mounting_type: "fixed" },
        capacity: {
            ...plant.capacity,
            rows: [
                { ...row, arrays: [array] },
                { ...row, state: "planned", entry: row.entry + 1 },
            ],
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: fixed, reminder: null }]),
        }),
    );
    let current: components["schemas"]["PanelCare"] = {
        parameters_revision: 1,
        panel_washing: null,
        snow_clearing: null,
    };
    await page.route("**/plants/21/panel-care/", (route) => {
        if (route.request().method() === "PUT") {
            current = {
                ...route.request().postDataJSON(),
                parameters_revision: 2,
            };
        }
        return route.fulfill({ json: current });
    });
    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    const snow = page.getByRole("combobox", {
        name: en.PlantWorkspace.panelCare.snow,
    });
    await expect(snow).toBeVisible();
    const tracker = snow.locator('option[value="tracker"]');
    await expect(tracker).toHaveCount(0);

    current = { ...current, snow_clearing: "tracker" };
    await page.reload();
    await expect(snow).toHaveValue("tracker");
    await snow.selectOption("melt");
    const form = page.locator("form").filter({ has: snow });
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(form.locator(".form-status")).toBeVisible();
    await expect(tracker).toHaveCount(0);
    expect(current.snow_clearing).toBe("melt");
});
