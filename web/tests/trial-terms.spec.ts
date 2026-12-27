import { test } from "@playwright/test";
import { mockApi } from "./support/workspace";

test("a page left open asks for the terms notice while the mocks are set up again", async ({ page }) => {
    await mockApi(page);
    await page.goto("/app/");
    const asking = page.evaluate(async () => {
        for (let i = 0; i < 600; i++) await fetch("/api/tenants/1/terms/");
    });
    for (let i = 0; i < 30; i++) await mockApi(page);
    await asking;
});
