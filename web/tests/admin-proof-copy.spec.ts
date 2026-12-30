import path from "node:path";
import { expect, test } from "./support/test";

const reply = "Your comparison is ready.\nOpen the private link.";

test.beforeEach(async ({ page }) => {
    await page.route("http://127.0.0.1/proof-copy.js", (route) =>
        route.fulfill({
            path: path.resolve(
                "../src/pyracast/regions/static/pyracast/proof-copy.js",
            ),
            contentType: "application/javascript",
        }),
    );
    await page.route("http://127.0.0.1/admin/delivery/", (route) =>
        route.fulfill({
            contentType: "text/html",
            body: `<!doctype html><html lang="en"><title>Delivery</title><body>
                <label>Private link<input readonly id="link" value="https://example.org/"></label>
                <button data-copy="link" data-done="Copied">Copy link</button>
                <label>Reply<textarea readonly id="reply">${reply}</textarea></label>
                <button data-copy="reply" data-done="Copied">Copy reply</button>
                <script src="/proof-copy.js" defer></script></body></html>`,
        }),
    );
    await page.goto("http://127.0.0.1/admin/delivery/");
});

test("copying a reply puts its text on the clipboard and confirms the press", async ({
    page,
}) => {
    await page.evaluate(() => {
        let copied = "";
        Object.defineProperty(navigator, "clipboard", {
            value: {
                readText: () => Promise.resolve(copied),
                writeText(text: string) {
                    copied = text;
                    return Promise.resolve();
                },
            },
        });
    });
    await page.getByRole("button", { name: "Copy reply" }).click();
    await expect(page.getByRole("button", { name: "Copied" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Copy link" })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
        reply,
    );
});

test("without a clipboard the private link is selected for manual copying", async ({
    page,
}) => {
    await page.evaluate(() =>
        Object.defineProperty(navigator, "clipboard", { value: undefined }),
    );
    const button = page.getByRole("button", { name: "Copy link" });
    await button.click();
    const link = page.getByRole("textbox", { name: "Private link" });
    await expect(link).toBeFocused();
    expect(
        await link.evaluate((input: HTMLInputElement) => [
            input.selectionStart,
            input.selectionEnd,
        ]),
    ).toEqual([0, "https://example.org/".length]);
    await expect(button).toBeVisible();
});
