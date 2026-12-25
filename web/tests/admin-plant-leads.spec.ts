import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { expect, test, type Page } from "./support/test";

// What each plant's request answers: a lead in MWh, a plant without one, a failure, a lost
// connection or the end of the session.
type Answer =
    `lead ${number}` | "none" | "broken" | "lost" | "confirm" | "sign-in";

const row = (name: string) => `<li class="row" data-figures="/figures/${name}">
    ${name}<p data-unreadable hidden>Could not be read</p></li>`;

function leadsPage(names: string[]) {
    if (!names.length)
        return `<!doctype html><html lang="en"><title>Leads</title><body><div data-plant-leads>
        <p>No plant can be compared yet.</p></div><script src="/admin-plant-leads.js" defer></script></body></html>`;
    return `<!doctype html><html lang="en"><title>Leads</title><body><div data-plant-leads>
        <p role="status" data-reading-state data-finished="All plants are read." data-incomplete="Some plants could not be read.">Reading</p>
        <progress max="${names.length}" value="0" aria-label="Plants read"></progress>
        <p role="alert" data-stopped hidden>Reading stopped</p>
        <section><h2>Leads</h2><ul data-leads></ul><p data-no-lead hidden>No plant this time.</p></section>
        <section data-section hidden><h2>No lead</h2><ul data-others></ul></section>
        <section data-section><h2>Not read yet</h2><ul data-unread>${names.map(row).join("")}</ul></section>
        </div><script src="/admin-plant-leads.js" defer></script></body></html>`;
}

async function withLeads(
    page: Page,
    answers: Record<string, Answer>,
    run: (requests: string[]) => Promise<void>,
) {
    const script = await readFile(
        path.resolve(
            "../src/pyracast/regions/static/pyracast/admin-plant-leads.js",
        ),
    );
    const requests: string[] = [];
    const server = createServer((request, response) => {
        const url = request.url ?? "/";
        response.setHeader("Content-Type", "text/html; charset=utf-8");
        if (url === "/admin-plant-leads.js") {
            response.setHeader("Content-Type", "application/javascript");
            response.end(script);
            return;
        }
        const asked = Object.entries(answers).find(
            ([name]) => url === `/figures/${name}`,
        );
        if (!asked) {
            response.end(leadsPage(Object.keys(answers)));
            return;
        }
        const [name, answer] = asked;
        requests.push(name);
        if (answer === "lost") {
            request.socket.destroy();
        } else if (answer === "sign-in") {
            response.writeHead(302, { Location: "/admin/login/" });
            response.end();
        } else if (answer === "confirm" || answer === "broken") {
            response.writeHead(answer === "confirm" ? 403 : 500);
            response.end("<p>Refused</p>");
        } else {
            const lead = answer.startsWith("lead ") ? answer.slice(5) : null;
            response.end(
                `<li${lead === null ? "" : ` data-lead="${lead}"`}>${name}</li>`,
            );
        }
    });
    await new Promise<void>((resolve) =>
        server.listen(0, "127.0.0.1", resolve),
    );
    const address = server.address();
    if (!address || typeof address === "string") throw new Error("No port");
    try {
        await page.goto(`http://127.0.0.1:${address.port}/admin/plants/`);
        await run(requests);
    } finally {
        await new Promise((resolve) => server.close(resolve));
    }
}

test("the largest lead stands first and a broken plant stops no other", async ({
    page,
}) => {
    await withLeads(
        page,
        {
            Small: "lead 0.25",
            Broken: "broken",
            Large: "lead 10.5",
            Lost: "none",
            Middle: "lead 2",
        },
        async (requests) => {
            await expect(page.getByRole("status")).toHaveText(
                "Some plants could not be read.",
            );
            expect(requests).toEqual([
                "Small",
                "Broken",
                "Large",
                "Lost",
                "Middle",
            ]);
            await expect(page.locator("[data-leads] li")).toHaveText([
                "Large",
                "Middle",
                "Small",
            ]);
            await expect(page.locator("[data-others] li")).toHaveText(["Lost"]);
            await expect(page.locator("[data-unread] li")).toHaveCount(1);
            await expect(page.locator("[data-unreadable]")).toBeVisible();
            await expect(page.getByText("No plant this time.")).toBeHidden();
            await expect(page.locator("progress")).toBeHidden();
        },
    );
});

test("a month without a lead says so and hides the empty list", async ({
    page,
}) => {
    await withLeads(page, { Lost: "none" }, async () => {
        await expect(page.getByText("No plant this time.")).toBeVisible();
        await expect(page.getByRole("status")).toHaveText(
            "All plants are read.",
        );
        await expect(
            page.getByRole("heading", { name: "Not read yet" }),
        ).toBeHidden();
    });
});

test("a plant that could not be read leaves open whether anybody leads", async ({
    page,
}) => {
    await withLeads(page, { Behind: "none", Cut: "lost" }, async () => {
        await expect(page.getByRole("status")).toHaveText(
            "Some plants could not be read.",
        );
        await expect(page.locator("[data-unreadable]")).toBeVisible();
        await expect(page.getByText("No plant this time.")).toBeHidden();
    });
});

test("nothing is asked where no plant can be compared", async ({ page }) => {
    await withLeads(page, {}, async (requests) => {
        await expect(
            page.getByText("No plant can be compared yet."),
        ).toBeVisible();
        expect(requests).toEqual([]);
    });
});

for (const ended of ["confirm", "sign-in"] as const) {
    test(`reading ends when the console asks for a ${ended}`, async ({
        page,
    }) => {
        await withLeads(
            page,
            { First: "lead 1", Second: ended, Third: "lead 2" },
            async (requests) => {
                await expect(page.getByText("Reading stopped")).toBeVisible();
                await expect(page.locator("[data-leads] li")).toHaveText([
                    "First",
                ]);
                await expect(page.locator("[data-unread] li")).toHaveCount(2);
                expect(requests).toEqual(["First", "Second"]);
            },
        );
    });
}
