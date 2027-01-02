import type { Page } from "@playwright/test";

/** Links and buttons of which a finger finds less than 44px of height; the skip link is for keys. */
export function lowTargets(page: Page) {
    return page
        .locator(
            'a:not([href="#main-content"]):visible, button:visible, summary:visible',
        )
        .evaluateAll((targets) =>
            targets
                .filter((target) => {
                    target.scrollIntoView({ block: "center" });
                    const { x, y, width, height } =
                        target.getBoundingClientRect();
                    const across = x + Math.min(width / 2, 20);
                    let reach = 0;
                    for (let down = y - 22; down < y + height + 22; down++)
                        if (
                            target.contains(
                                document.elementFromPoint(across, down),
                            )
                        )
                            reach++;
                    // A box between two pixels loses one of them.
                    return width > 1 && reach < 43;
                })
                .map(({ textContent }) => textContent),
        );
}

/** Texts that leave the screen on the right, where nothing scrolls to them. */
export function cutTexts(page: Page) {
    return page
        .locator(
            "header :is(a, summary), main :is(a, button, h2, h3, p, b, dd, th, td), main figure p span, footer a",
        )
        .evaluateAll((elements) => {
            const scrolls = ({ parentElement: box }: Element): boolean =>
                box !== null &&
                (getComputedStyle(box).overflowX === "auto" || scrolls(box));
            return elements
                .filter(
                    (element) =>
                        element.checkVisibility({
                            contentVisibilityAuto: true,
                        }) &&
                        !scrolls(element) &&
                        element.getBoundingClientRect().right > innerWidth + 1,
                )
                .map((element) => element.textContent);
        });
}
