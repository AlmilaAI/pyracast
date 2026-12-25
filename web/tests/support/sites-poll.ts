import type { Request } from "@playwright/test";
import { expect, type Page } from "./test";

// Call before the page opens. The page asks nothing new while a read is under way, so each poll
// first waits for the earlier reads to end. The jump stays below the 105 s request timeout, which
// would abort a read that starts at that moment.
export function sitesPoll(page: Page) {
    const underWay = new Set<Request>();
    const readsSites = (request: Request) =>
        new URL(request.url()).pathname === "/api/tenants/1/sites/";
    page.on("request", (request) => {
        if (readsSites(request)) underWay.add(request);
    });
    page.on("requestfinished", (request) => underWay.delete(request));
    page.on("requestfailed", (request) => underWay.delete(request));

    return async () => {
        await expect.poll(() => underWay.size).toBe(0);
        const answered = page.waitForEvent("requestfinished", readsSites);
        await page.clock.fastForward(60_000);
        await page.evaluate(() => {
            window.dispatchEvent(new Event("visibilitychange"));
        });
        await answered;
    };
}
