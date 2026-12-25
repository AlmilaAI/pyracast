import { errorBody } from "./support/errors";
import { expect, test } from "./support/test";
import { answer, mockApi } from "./support/workspace";

const PAGE = "/app/stop-emails/#token=reader-secret";

test("a signed-out reader enters their own address to stop the emails without seeing other recipients", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    page.on("request", (request) => {
        expect(request.url()).not.toContain("reader-secret");
    });
    await page.route("**/api/email-refusals/preview/", (route) =>
        route.fulfill({
            json: answer("MailRefusalPreviewOutput", { valid: true }),
        }),
    );
    const refused: unknown[] = [];
    await page.route("**/api/email-refusals/", (route) => {
        refused.push(route.request().postDataJSON());
        return route.fulfill({
            json: answer("MailRefusalOutput", { received: true }),
        });
    });
    await page.goto(PAGE);
    await expect(page.getByRole("main")).toContainText(
        "Enter the email address that received this message.",
    );
    expect(refused).toEqual([]);
    await page.getByLabel("Your email address").fill("mehmet@ornek.example");
    await page.getByRole("button", { name: "Stop these emails" }).click();
    await expect(
        page.getByRole("heading", { name: "Request recorded" }),
    ).toBeVisible();
    await expect(page.getByRole("main")).toContainText(
        "If this email was sent to mehmet@ornek.example, we will no longer write to it",
    );
    await expect(page.getByRole("main").getByRole("button")).toHaveCount(0);
    expect(refused).toEqual([
        { token: "reader-secret", address: "mehmet@ornek.example" },
    ]);
});

test("a link without a usable token offers another way to stop the emails", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/email-refusals/preview/", (route) =>
        route.fulfill({
            status: 404,
            json: errorBody("not_found", "Not found."),
        }),
    );
    for (const address of [PAGE, "/app/stop-emails/"]) {
        await page.goto(address);
        await expect(page.getByRole("main").getByRole("alert")).toContainText(
            "Reply to the email and we stop writing to you.",
        );
    }
});

test("a question that could not be read can be asked again, also for another link", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    let fails = true;
    await page.route("**/api/email-refusals/preview/", (route) =>
        fails
            ? route.abort()
            : route.fulfill({
                  json: answer("MailRefusalPreviewOutput", { valid: true }),
              }),
    );
    await page.goto(PAGE);
    const main = page.getByRole("main");
    await expect(main.getByRole("alert")).toBeVisible();
    fails = false;
    await main.getByRole("button").click();
    await expect(page.getByLabel("Your email address")).toBeVisible();
    await page.evaluate(() => {
        window.location.hash = "";
    });
    await expect(main.getByRole("alert")).toContainText(
        "Reply to the email and we stop writing to you.",
    );
});
