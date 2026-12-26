import { expect, test } from "./support/test";
import { mockApi } from "./support/workspace";

for (const shared of [false, true]) {
    test(`a ${shared ? "shared" : "sole-recipient"} forecast can be stopped on a phone`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await mockApi(page, { anonymous: true });
        const token = "forecast-token";
        await page.route(
            "**/api/forecast-email/stop/preview/",
            async (route) => {
                expect(route.request().postDataJSON()).toEqual({ token });
                await route.fulfill({ json: { needs_address: shared } });
            },
        );
        let stopped = false;
        await page.route("**/api/forecast-email/stop/", async (route) => {
            expect(route.request().postDataJSON()).toEqual({
                token,
                address: shared ? "recipient@example.com" : "",
            });
            stopped = true;
            await route.fulfill({ status: 204 });
        });
        await page.goto(`/app/stop-forecast-emails/#token=${token}`);
        const stop = page.getByRole("button", { name: "Stop these emails" });
        await expect(stop).toBeVisible();
        expect(stopped).toBe(false);
        if (shared)
            await page
                .getByLabel("Email address")
                .fill("recipient@example.com");
        await stop.click();
        await expect(page.getByText(/Request received/)).toBeVisible();
        expect(stopped).toBe(true);
    });
}

test("a forecast preview cannot stop emails", async ({ page }) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/forecast-email/stop/**", () => {
        throw new Error("A preview must not call the stop API.");
    });
    await page.goto("/app/stop-forecast-emails/#token=preview");
    await expect(
        page.getByText("This email was a preview.", { exact: false }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Stop these emails" }),
    ).toHaveCount(0);
});
