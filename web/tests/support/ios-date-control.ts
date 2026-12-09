import type { Page } from "@playwright/test";

// Replays WebKit's iOS sizing of a native date control (RenderThemeIOS adjustInputElementButtonStyle): it overrides
// the page's padding and box sizing and floors the width at the widest medium-style date; appearance: none opts out.
export async function sizeDateControlsAsIos(page: Page) {
    await page.locator('input[type="date"]').evaluateAll((inputs) => {
        const canvas = document.createElement("canvas").getContext("2d")!;
        const format = new Intl.DateTimeFormat(navigator.language, {
            dateStyle: "medium",
        });
        for (const input of inputs) {
            if (!(input instanceof HTMLInputElement)) continue;
            const style = getComputedStyle(input);
            if (style.appearance === "none") continue;
            canvas.font = style.font;
            let widest = 0;
            for (let month = 0; month < 12; month++)
                for (let day = 1; day <= 31; day++)
                    widest = Math.max(
                        widest,
                        canvas.measureText(
                            format.format(new Date(2026, month, day)),
                        ).width,
                    );
            input.style.setProperty("box-sizing", "content-box", "important");
            input.style.setProperty("padding-block", "0", "important");
            input.style.setProperty("padding-inline", "0.5em", "important");
            input.style.setProperty(
                "min-width",
                `${Math.ceil(widest)}px`,
                "important",
            );
        }
    });
}
