import type { Page } from "@playwright/test";

// A constructed stylesheet is not an inline style element, so the page's nonce-only style policy allows it.
export async function withFont(
    page: Page,
    font: string | null,
    check: () => Promise<void>,
) {
    if (!font) return check();
    const override = await page.evaluateHandle((family) => {
        const sheet = new CSSStyleSheet();
        sheet.replaceSync(`* { font-family: ${family} !important; }`);
        document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
        return sheet;
    }, font);
    try {
        await check();
    } finally {
        await page.evaluate((sheet) => {
            document.adoptedStyleSheets = document.adoptedStyleSheets.filter(
                (adopted) => adopted !== sheet,
            );
        }, override);
        await override.dispose();
    }
}
