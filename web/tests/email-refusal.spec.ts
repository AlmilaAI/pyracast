import type { Page } from "@playwright/test";
import { errorBody } from "./support/errors";
import { expect, test } from "./support/test";
import { answer, mockApi } from "./support/workspace";

const PAGE = "/app/stop-emails/#token=reader-secret";
const QUESTION = "No more commercial emails?";
const PRESS = "Do not send them again";
const stopped = (address: string) =>
    `Done. We will no longer send commercial emails to ${address}.`;

type Answer = {
    addresses: { choice: number; address: string }[];
    refused_on: string | null;
};

// Collects the presses; `answers` gives the mask and first day the server would answer with.
async function refusalPage(
    page: Page,
    preview: Answer,
    answers: Answer = { addresses: [], refused_on: null },
) {
    await mockApi(page, { anonymous: true });
    page.on("request", (request) => {
        expect(request.url()).not.toContain("reader-secret");
    });
    await page.route("**/api/email-refusals/preview/", (route) =>
        route.fulfill({ json: answer("MailRefusalOutput", preview) }),
    );
    const pressed: unknown[] = [];
    await page.route("**/api/email-refusals/", (route) => {
        pressed.push(route.request().postDataJSON());
        return route.fulfill({ json: answer("MailRefusalOutput", answers) });
    });
    await page.goto(PAGE);
    return pressed;
}

test("a mail to one address stops with one press, and opening the page sends nothing", async ({
    page,
}) => {
    const pressed = await refusalPage(
        page,
        {
            addresses: [{ choice: 0, address: "in…@ornek.example" }],
            refused_on: null,
        },
        {
            addresses: [{ choice: 0, address: "in…@ornek.example" }],
            refused_on: "2026-12-31",
        },
    );
    const main = page.getByRole("main");
    await expect(main.getByRole("heading", { name: QUESTION })).toBeVisible();
    await expect(main).toContainText(
        "We will not send introductions or offers to in…@ornek.example.",
    );
    expect(pressed).toEqual([]);
    await main.getByRole("button", { name: PRESS }).click();
    await expect(main.getByRole("heading")).toHaveText(
        stopped("in…@ornek.example"),
    );
    await expect(main.getByRole("heading")).toBeFocused();
    await expect(main).toContainText(
        "Your forecast, report and account emails continue.",
    );
    await expect(main).toContainText("You asked on 31 December 2026");
    await expect(main.getByRole("button")).toHaveCount(0);
    expect(pressed).toEqual([{ token: "reader-secret", choice: 0 }]);
});

test("a second visit shows the first day and still takes another address", async ({
    page,
}) => {
    const pressed = await refusalPage(page, {
        addresses: [{ choice: 0, address: "in…@ornek.example" }],
        refused_on: "2026-12-28",
    });
    const main = page.getByRole("main");
    await expect(main.getByRole("heading")).toHaveText(
        stopped("in…@ornek.example"),
    );
    await expect(main).toContainText("You asked on 28 December 2026");
    await main.getByText("It came to another address of mine").click();
    await main.getByLabel("Your email address").fill("gizli@ornek.example");
    await main.getByRole("button", { name: PRESS }).click();
    await expect(main.getByRole("heading")).toHaveText(
        stopped("gizli@ornek.example"),
    );
    await expect(main.getByRole("heading")).toBeFocused();
    // Whether the typed address stood on the mail, or was refused before, stays unsaid.
    await expect(main).not.toContainText("You asked on");
    expect(pressed).toEqual([
        { token: "reader-secret", address: "gizli@ornek.example" },
    ]);
});

test("a mail to several asks which address and sends nothing without one", async ({
    page,
}) => {
    const pressed = await refusalPage(
        page,
        {
            // The recipient between them is one of ours.
            addresses: [
                { choice: 0, address: "ay…@ornek.example" },
                { choice: 2, address: "me…@ornek.example" },
            ],
            refused_on: null,
        },
        {
            addresses: [{ choice: 2, address: "me…@ornek.example" }],
            refused_on: "2026-12-31",
        },
    );
    const main = page.getByRole("main");
    await main.getByRole("button", { name: PRESS }).click();
    await expect(main.getByRole("heading", { name: QUESTION })).toBeVisible();
    expect(pressed).toEqual([]);
    await main.getByRole("radio", { name: "me…@ornek.example" }).check();
    await main.getByRole("button", { name: PRESS }).click();
    await expect(main.getByRole("heading")).toHaveText(
        stopped("me…@ornek.example"),
    );
    expect(pressed).toEqual([{ token: "reader-secret", choice: 2 }]);
});

test("a mail without a visible recipient asks for the address at once", async ({
    page,
}) => {
    const pressed = await refusalPage(page, {
        addresses: [],
        refused_on: null,
    });
    const main = page.getByRole("main");
    await main.getByLabel("Your email address").fill("gizli@ornek.example");
    await main.getByRole("button", { name: PRESS }).click();
    await expect(main.getByRole("heading")).toHaveText(
        stopped("gizli@ornek.example"),
    );
    expect(pressed).toEqual([
        { token: "reader-secret", address: "gizli@ornek.example" },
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
            "Reply to the email and we will not write again.",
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
                  json: answer("MailRefusalOutput", {
                      addresses: [{ choice: 0, address: "in…@ornek.example" }],
                      refused_on: null,
                  }),
              }),
    );
    await page.goto(PAGE);
    const main = page.getByRole("main");
    await expect(main.getByRole("alert")).toBeVisible();
    fails = false;
    await main.getByRole("button").click();
    await expect(main.getByRole("button", { name: PRESS })).toBeVisible();
    await page.evaluate(() => {
        window.location.hash = "";
    });
    await expect(main.getByRole("alert")).toContainText(
        "Reply to the email and we will not write again.",
    );
});

test("without scripts the page says how to stop the emails", async ({
    browser,
    baseURL,
}) => {
    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        locale: "tr-TR",
    });
    try {
        const page = await context.newPage();
        await page.goto("/app/stop-emails/");
        const says = page.locator("main noscript p");
        await expect(says).toBeVisible();
        await expect(says).toHaveText(
            "E-postayı yanıtlayın, bir daha yazmayalım.",
        );
        await expect(page.getByRole("progressbar")).toBeHidden();
    } finally {
        await context.close();
    }
});
