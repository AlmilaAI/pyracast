import { expect, test } from "./support/test";
import { readFile } from "node:fs/promises";
import { createServer, type Server } from "node:http";
import path from "node:path";
import {
    expectCoordinateComposition,
    expectCoordinateDrop,
    expectCoordinatePastes,
    expectCoordinateReplacement,
    expectCoordinateTyping,
    paste,
} from "./support/coordinate-pastes";

async function serveConsolePage(page: string) {
    const assets = path.resolve("../src/pyracast/regions/static/pyracast");
    const [script, stylesheet] = await Promise.all([
        readFile(path.join(assets, "admin-workspace.js")),
        readFile(path.join(assets, "admin-workspace.css")),
    ]);
    const posts: string[] = [];
    const firstPost = Promise.withResolvers<void>();
    const answers = Promise.withResolvers<void>();
    const server = createServer(
        (request, response) =>
            void (async () => {
                if (request.method === "POST") {
                    let body = "";
                    for await (const chunk of request) body += chunk.toString();
                    posts.push(body);
                    firstPost.resolve();
                    await answers.promise;
                    response.writeHead(303, { Location: "/admin/plants/7/" });
                    response.end();
                    return;
                }
                if (request.url === "/admin-workspace.js") {
                    response.setHeader(
                        "Content-Type",
                        "application/javascript",
                    );
                    response.end(script);
                    return;
                }
                if (request.url === "/admin-workspace.css") {
                    response.setHeader("Content-Type", "text/css");
                    response.end(stylesheet);
                    return;
                }
                response.setHeader("Content-Type", "text/html; charset=utf-8");
                response.end(page);
            })(),
    );
    await new Promise<void>((resolve) =>
        server.listen(0, "127.0.0.1", resolve),
    );
    const address = server.address();
    if (!address || typeof address === "string") throw new Error("No port");
    return {
        server,
        posts,
        firstPost: firstPost.promise,
        answerPosts: answers.resolve,
        origin: `http://127.0.0.1:${address.port}`,
    };
}

function close(server: Server) {
    return new Promise((resolve) => server.close(resolve));
}

const progressHeading =
    '<h2 id="history-result" tabindex="-1" data-page-focus>Collection progress</h2>';

for (const { title, markup, focused } of [
    {
        title: "focuses the requested collection progress",
        markup: progressHeading,
        focused: "#history-result",
    },
    {
        title: "leaves focus on the page when it has no target",
        markup: '<button type="button">Fetch missing days</button>',
        focused: "body",
    },
    {
        title: "focuses the error summary before the progress heading",
        markup: `${progressHeading}<div tabindex="-1" role="alert" data-error-summary>Choose a date.</div>`,
        focused: "[data-error-summary]",
    },
]) {
    test(`the console ${title}`, async ({ page }) => {
        const { server, origin } =
            await serveConsolePage(`<!doctype html><html lang="en"><title>Past plans</title>
              <body>${markup}<script src="/admin-workspace.js" defer></script></body></html>`);
        try {
            await page.goto(origin);
            await expect(page.locator(focused)).toBeFocused();
        } finally {
            await close(server);
        }
    });
}

test("a console form is sent once and keeps the pressed action", async ({
    page,
}) => {
    const { server, posts, firstPost, answerPosts, origin } =
        await serveConsolePage(`<!doctype html><html lang="en"><title>Plant</title>
          <form method="post" action="/admin/plants/7/">
            <input type="hidden" name="binding_id" value="3">
            <button type="submit" name="action" value="validate">Validate connection</button>
          </form><script src="/admin-workspace.js" defer></script></html>`);
    try {
        const secondSubmit = Promise.withResolvers<boolean>();
        await page.exposeFunction("reportSecondSubmit", secondSubmit.resolve);
        await page.goto(`${origin}/admin/plants/7/`);
        const validate = page.getByRole("button", {
            name: "Validate connection",
        });
        const box = await validate.boundingBox();
        if (!box) throw new Error("No button box");
        // Registered after the deferred script's listener, so it sees the guard's decision;
        // page.evaluate cannot run once the held navigation is pending.
        await page.evaluate(() => {
            const { reportSecondSubmit } = window as unknown as {
                reportSecondSubmit: (prevented: boolean) => void;
            };
            let submits = 0;
            document.addEventListener("submit", (event) => {
                if (++submits === 2) reportSecondSubmit(event.defaultPrevented);
            });
        });
        await validate.click({ noWaitAfter: true });
        await firstPost;
        await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
        expect(await secondSubmit.promise).toBe(true);
        const redirected = page.waitForEvent("load");
        answerPosts();
        await redirected;
        expect(posts).toEqual(["binding_id=3&action=validate"]);
    } finally {
        answerPosts();
        await close(server);
    }
});

test("a form its own script sends is never blocked by the console guard", async ({
    page,
}) => {
    const { server, answerPosts, origin } =
        await serveConsolePage(`<!doctype html><html lang="en"><title>Upload</title>
          <form method="post" data-own><button type="submit">Preview</button></form>
          <output></output>
          <script>
            let sent = 0;
            document.querySelector("[data-own]").addEventListener("submit", (event) => {
              event.preventDefault();
              document.querySelector("output").textContent = String(++sent);
            });
          </script><script src="/admin-workspace.js" defer></script></html>`);
    try {
        await page.goto(`${origin}/admin/plants/7/historical-import/`);
        const preview = page.getByRole("button", { name: "Preview" });
        await preview.click();
        await preview.click();
        await expect(page.locator("output")).toHaveText("2");
    } finally {
        answerPosts();
        await close(server);
    }
});

test("figures of one plant are hidden once another is chosen", async ({
    page,
}) => {
    const { server, answerPosts, origin } =
        await serveConsolePage(`<!doctype html><html lang="en"><title>Figures</title>
          <link rel="stylesheet" href="/admin-workspace.css">
          <label for="plant">Plant</label>
          <select id="plant" data-compared-value="7">
            <option value="7" selected>Lake</option><option value="8">Hill</option>
          </select>
          <form class="panel form" data-compared-figures><button>Look at the email</button></form>
          <script src="/admin-workspace.js" defer></script></html>`);
    try {
        await page.goto(`${origin}/admin/emails/comparison/`);
        const send = page.getByRole("button", { name: "Look at the email" });
        await expect(send).toBeVisible();
        await page.getByLabel("Plant").selectOption("Hill");
        await expect(send).toBeHidden();
        await page.getByLabel("Plant").selectOption("Lake");
        await expect(send).toBeVisible();
    } finally {
        answerPosts();
        await close(server);
    }
});

test("a page that reads for long says so until it is shown again", async ({
    page,
}) => {
    const reading = '<p role="status" data-reading="Reading"></p>';
    // The frame takes the answers, so the pressed page stays.
    const { server, answerPosts, origin } =
        await serveConsolePage(`<!doctype html><html lang="en"><title>Companies</title>
          <div class="row-main"><a class="row-title" href="/next" target="next">Comparison</a>${reading}</div>
          <form method="post" target="next"><button>Continue</button>${reading}</form>
          <iframe name="next" title="Next page"></iframe>
          <script src="/admin-workspace.js" defer></script></html>`);
    try {
        await page.goto(`${origin}/admin/emails/comparison/`);
        const [ofTheLink, ofTheForm] = [0, 1].map((index) =>
            page.locator("body > * > [data-reading]").nth(index),
        );
        await page.getByRole("link", { name: "Comparison" }).click();
        await expect(ofTheLink).toHaveText("Reading");
        await expect(ofTheForm).toBeEmpty();
        await page.evaluate(() =>
            window.dispatchEvent(new Event("pageshow")),
        );
        await expect(ofTheLink).toBeEmpty();
        await page
            .getByRole("button", { name: "Continue" })
            .click({ noWaitAfter: true });
        await expect(ofTheForm).toHaveText("Reading");
    } finally {
        answerPosts();
        await close(server);
    }
});

const coordinateCopy = {
    en: [
        "Enter a latitude from -90 to 90, such as 41.0082.",
        "Enter a longitude from -180 to 180, such as 28.9784.",
    ],
    tr: [
        "-90 ile 90 arasında bir enlem girin. Örnek: 41,0082.",
        "-180 ile 180 arasında bir boylam girin. Örnek: 28,9784.",
    ],
} as const;

function consoleCoordinates(
    language: keyof typeof coordinateCopy,
    stored: boolean,
) {
    const errors = coordinateCopy[language];
    return `<!doctype html><html lang="${language}"><title>Location</title>
            <link rel="stylesheet" href="/admin-workspace.css">
            <form method="post">
              <fieldset data-coordinate-fields ${stored ? "data-stored-coordinates" : ""}>
                <p id="coordinate-hint" data-coordinate-hint hidden>Paste a pair into either field.</p>
                <div class="field">
                  <label for="id_latitude">Latitude</label>
                  <input id="id_latitude" name="latitude" value="36.9">
                  <span id="id_latitude_paste_error" role="alert" data-coordinate-error="${errors[0]}"></span>
                </div>
                <div class="field">
                  <label for="id_longitude">Longitude</label>
                  <input id="id_longitude" name="longitude" value="30.7" aria-describedby="server-error"${stored ? "" : ' aria-invalid="true"'}>
                  <span id="server-error">${stored ? "An existing field description." : "This location needs a new survey."}</span>
                  <span id="id_longitude_paste_error" role="alert" data-coordinate-error="${errors[1]}"></span>
                </div>
              </fieldset>
              <button type="button">Check location</button>
            </form><script src="/admin-workspace.js" defer></script></html>`;
}

for (const language of ["en", "tr"] as const)
    test(`the console edits and pastes coordinates in ${language}`, async ({
        page,
    }) => {
        const errors = coordinateCopy[language];
        const { server, answerPosts, origin } = await serveConsolePage(
            consoleCoordinates(language, true),
        );
        try {
            await page.goto(`${origin}/admin/plants/7/details/`);
            const latitude = page.getByLabel("Latitude");
            const longitude = page.getByLabel("Longitude");
            const decimal = language === "en" ? "." : ",";
            await expect(latitude).toHaveValue(`36${decimal}9000`);
            await expect(longitude).toHaveValue(`30${decimal}7000`);
            await expect(longitude).toHaveAccessibleDescription(
                /Paste a pair.*An existing field description|An existing field description.*Paste a pair/,
            );
            await expectCoordinatePastes(latitude, longitude, decimal, errors);
            await expectCoordinateTyping(latitude, decimal);
            await expectCoordinateTyping(longitude, decimal);
            await longitude.selectText();
            expect(await paste(longitude, "not coordinates")).toBe(true);
            await expect(
                page.getByRole("alert").filter({ hasText: errors[1] }),
            ).toBeVisible();
            await longitude.press("Backspace");
            await expect(
                page.getByText(errors[1], { exact: true }),
            ).toBeHidden();
            await longitude.pressSequentially("180.1");
            expect(
                await longitude.evaluate(
                    (input: HTMLInputElement) => input.validity.patternMismatch,
                ),
            ).toBe(true);
            await expect(longitude).toHaveAttribute("title", errors[1]);
            await longitude.press("Tab");
            await expect(longitude).toHaveValue("180.1");
        } finally {
            answerPosts();
            await close(server);
        }
    });

for (const [edit, verify] of [
    ["composition", expectCoordinateComposition],
    ["drop", expectCoordinateDrop],
    ["replacement", expectCoordinateReplacement],
] as const) {
    test(`console coordinate ${edit} preserves the last accepted draft and selection`, async ({
        page,
    }) => {
        const { server, answerPosts, origin } = await serveConsolePage(
            consoleCoordinates("en", true),
        );
        try {
            await page.goto(`${origin}/admin/plants/7/details/`);
            await verify(page.getByLabel("Latitude"));
        } finally {
            answerPosts();
            await close(server);
        }
    });
}

test("the console retains a bound coordinate and replaces it on a valid paste", async ({
    page,
}) => {
    const { server, answerPosts, origin } = await serveConsolePage(
        consoleCoordinates("en", false),
    );
    try {
        await page.goto(`${origin}/admin/plants/7/details/`);
        const latitude = page.getByLabel("Latitude");
        const longitude = page.getByLabel("Longitude");
        await expect(latitude).toHaveValue("36.9");
        await expect(longitude).toHaveValue("30.7");
        await longitude.focus();
        await longitude.press("End");
        expect(await paste(longitude, "letters")).toBe(true);
        await expect(longitude).toHaveValue("30.7");
        await expect(longitude).toHaveAccessibleDescription(
            /Enter a longitude/,
        );
        await longitude.press("Shift+ArrowLeft");
        expect(await paste(longitude, "5")).toBe(true);
        await expect(longitude).toHaveValue("5");
        await expect(longitude).not.toHaveAccessibleDescription(
            /Enter a longitude/,
        );
    } finally {
        answerPosts();
        await close(server);
    }
});

test("a refused console paste leaves the server error visible and clears on blur", async ({
    page,
}) => {
    const serverError = "This location needs a new survey.";
    const { server, answerPosts, origin } = await serveConsolePage(
        consoleCoordinates("en", false),
    );
    try {
        await page.goto(`${origin}/admin/plants/7/details/`);
        const longitude = page.getByLabel("Longitude");
        const latitude = page.getByLabel("Latitude");
        const error = page
            .getByRole("alert")
            .filter({ hasText: coordinateCopy.en[1] });
        await longitude.focus();
        expect(await paste(longitude, "letters")).toBe(true);
        await expect(error).toBeVisible();
        await expect(
            page.getByText(serverError, { exact: true }),
        ).toBeVisible();
        await expect(longitude).toHaveAccessibleDescription(
            /This location needs a new survey/,
        );
        await expect(longitude).toHaveAttribute("aria-invalid", "true");
        await latitude.focus();
        await expect.soft(error).toBeHidden();
        await expect(
            page.getByText(serverError, { exact: true }),
        ).toBeVisible();
        await expect(longitude).toHaveAttribute("aria-invalid", "true");
        expect(await paste(latitude, "letters")).toBe(true);
        await expect(latitude).not.toHaveAttribute("aria-invalid", "true");
        await latitude.fill("90.1");
        expect(await paste(latitude, "letters")).toBe(true);
        await expect(latitude).toHaveAttribute("aria-invalid", "true");
        await latitude.fill("90");
        await expect(latitude).not.toHaveAttribute("aria-invalid", "true");
    } finally {
        answerPosts();
        await close(server);
    }
});

test("dismissing a console paste error leaves the next button under the pointer", async ({
    page,
}) => {
    const { server, answerPosts, origin } = await serveConsolePage(
        consoleCoordinates("en", true),
    );
    try {
        await page.setViewportSize({ width: 320, height: 720 });
        await page.goto(`${origin}/admin/plants/7/details/`);
        const longitude = page.getByLabel("Longitude");
        const action = page.getByRole("button", {
            name: /^(Check location|Location checked)$/,
        });
        await action.evaluate((button) => {
            button.addEventListener("click", () => {
                button.textContent = "Location checked";
            });
        });
        await longitude.focus();
        expect(await paste(longitude, "letters")).toBe(true);
        const error = page
            .getByRole("alert")
            .filter({ hasText: coordinateCopy.en[1] });
        await expect(error).toBeVisible();
        const position = (await action.boundingBox())!;
        await action.click();
        await expect(error).toBeHidden();
        expect((await action.boundingBox())!.y).toBe(position.y);
        await expect(action).toHaveText("Location checked");
    } finally {
        answerPosts();
        await close(server);
    }
});
