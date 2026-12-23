import type { Page } from "./test";

export const asksBeforeLeaving = (page: Page) =>
    page.evaluate(() => {
        const leaving = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(leaving);
        return leaving.defaultPrevented;
    });
