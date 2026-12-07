import { expect, type Locator } from "@playwright/test";

export type CoordinatePaste =
    | { text: string; pair: readonly [string, string] }
    | { text: string; single: string }
    | { text: string; longitude: string }
    | { text: string };

export const coordinatePastes: readonly CoordinatePaste[] = [
    { text: "41.0082,28.9784", pair: ["41.0082", "28.9784"] },
    { text: "41.0082, 28.9784", pair: ["41.0082", "28.9784"] },
    { text: "41,0082; 28,9784", pair: ["41.0082", "28.9784"] },
    { text: "41.0082 28.9784", pair: ["41.0082", "28.9784"] },
    { text: "41,0082, 28,9784", pair: ["41.0082", "28.9784"] },
    { text: "41,5 28,9", pair: ["41.5", "28.9"] },
    { text: " -41.5 ; 28.9 ", pair: ["-41.5", "28.9"] },
    { text: "41.5\t-28.9", pair: ["41.5", "-28.9"] },
    { text: "-41.5,-28", pair: ["-41.5", "-28"] },
    { text: "-41,-28", pair: ["-41", "-28"] },
    { text: "41 , 29", pair: ["41", "29"] },
    { text: "-41; -29", pair: ["-41", "-29"] },
    { text: "-90, 180", pair: ["-90", "180"] },
    { text: "1.234,5" },
    { text: "-1.234,5" },
    { text: "1,234.5" },
    { text: "1,123.5" },
    { text: "12.345,67" },
    { text: "41,0082.5" },
    { text: "41,0082", single: "41.0082" },
    { text: "-36,9", single: "-36.9" },
    { text: "41", single: "41" },
    { text: " -41,0082345; -28,9784567 ", pair: ["-41.008235", "-28.978457"] },
    { text: "89.9999999, -179.9999999", pair: ["90", "-180"] },
    { text: "90.0000001, 28.9784" },
    { text: "41.0082, -180.0000001" },
    { text: "41.0082345", single: "41.008235" },
    { text: " -0,0000001 ", single: "0" },
    { text: "179,9999999", longitude: "180" },
    { text: "some text" },
    { text: "" },
    { text: "41,,29" },
    { text: "41 29 30" },
    { text: "41. 29" },
    { text: "NaN,29" },
    { text: "41.5, 0082" },
    { text: "91, 29" },
    { text: "41, 181" },
    { text: "1 234" },
    { text: "41,0082,28,9784" },
];

export function paste(field: Locator, text: string) {
    return field.evaluate((element, text) => {
        const data = new DataTransfer();
        data.setData("text/plain", text);
        const event = new ClipboardEvent("paste", {
            clipboardData: data,
            bubbles: true,
            cancelable: true,
        });
        element.dispatchEvent(event);
        return event.defaultPrevented;
    }, text);
}

export async function expectCoordinatePastes(
    latitude: Locator,
    longitude: Locator,
    decimal: "." | ",",
    errors: readonly [string, string],
) {
    const localize = (text: string) => text.replace(".", decimal);
    const fields = [latitude, longitude] as const;
    for (const axis of [0, 1] as const) {
        const field = fields[axis];
        for (const entry of coordinatePastes) {
            await latitude.fill("31");
            await longitude.fill("32");
            await field.press("Home");
            expect(await paste(field, entry.text), entry.text).toBe(true);
            if ("pair" in entry) {
                await expect(latitude).toHaveValue(localize(entry.pair[0]));
                await expect(longitude).toHaveValue(localize(entry.pair[1]));
            } else {
                const single =
                    "single" in entry
                        ? entry.single
                        : axis === 1 && "longitude" in entry
                          ? entry.longitude
                          : undefined;
                await expect(field).toHaveValue(
                    single === undefined
                        ? ["31", "32"][axis]!
                        : localize(single),
                );
                await expect(fields[1 - axis]!).toHaveValue(
                    axis === 0 ? "32" : "31",
                );
                if (single === undefined && entry.text === "some text")
                    await expect(field).toHaveAccessibleDescription(
                        new RegExp(errors[axis].replaceAll(".", "[.]")),
                    );
            }
        }
    }
}

export async function expectCoordinateTyping(
    field: Locator,
    decimal: "." | ",",
) {
    await field.fill("");
    expect(
        await field.evaluate((input) =>
            input.dispatchEvent(
                new InputEvent("beforeinput", {
                    inputType: "insertText",
                    data: "字",
                    isComposing: true,
                    bubbles: true,
                    cancelable: true,
                }),
            ),
        ),
    ).toBe(true);
    await field.pressSequentially("a-4-1.00,82+345");
    await expect(field).toHaveValue("-41.008234");
    await field.press("End");
    await field.press("Backspace");
    await expect(field).toHaveValue("-41.00823");
    await field.press("ControlOrMeta+z");
    await expect(field).toHaveValue("-41.008234");
    await field.press("Home");
    await field.press("Shift+ArrowRight");
    await field.press("3");
    await expect(field).toHaveValue("341.008234");
    await field.press("Home");
    await field.press("Shift+ArrowRight");
    await field.press("-");
    await expect(field).toHaveValue("-41.008234");
    await field.press("Tab");
    await expect(field).toHaveValue(`-41${decimal}008234`);
}

function selection(field: Locator) {
    return field.evaluate((input: HTMLInputElement) => [
        input.selectionStart,
        input.selectionEnd,
    ]);
}

export async function expectCoordinateComposition(field: Locator) {
    const page = field.page();
    const session = await page.context().newCDPSession(page);
    try {
        await field.fill("41.00");
        await field.press("End");
        await session.send("Input.imeSetComposition", {
            text: "ab",
            selectionStart: 2,
            selectionEnd: 2,
        });
        await expect(field).toHaveValue("41.00ab");
        await session.send("Input.insertText", { text: "82" });
        await expect(field).toHaveValue("41.0082");

        await field.press("Home");
        await field.press("Shift+ArrowRight");
        await session.send("Input.imeSetComposition", {
            text: "abc",
            selectionStart: 3,
            selectionEnd: 3,
        });
        await expect(field).toHaveValue("abc1.0082");
        await session.send("Input.insertText", { text: "abc" });
        await expect(field).toHaveValue("41.0082");
        expect(await selection(field)).toEqual([0, 1]);
    } finally {
        await session.detach();
    }
}

export async function expectCoordinateDrop(field: Locator) {
    const page = field.page();
    await field.fill("41.0082");
    await field.press("Home");
    const box = (await field.boundingBox())!;
    const session = await page.context().newCDPSession(page);
    try {
        for (const type of ["dragEnter", "dragOver", "drop"] as const) {
            await session.send("Input.dispatchDragEvent", {
                type,
                x: box.x + box.width / 2,
                y: box.y + box.height / 2,
                data: {
                    items: [{ mimeType: "text/plain", data: "letters" }],
                    dragOperationsMask: 1,
                },
            });
        }
        await expect(field).toHaveValue("41.0082");
        expect(await selection(field)).toEqual([0, 0]);
    } finally {
        await session.detach();
    }
}

export async function expectCoordinateReplacement(field: Locator) {
    await field.evaluate((input: HTMLInputElement) => {
        input.setRangeText("-41,0082", 0, input.value.length, "end");
        input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await expect(field).toHaveValue("-41,0082");
    await field.evaluate(
        (input: HTMLInputElement) =>
            new Promise<void>((resolve) => {
                input.addEventListener("selectionchange", () => resolve(), {
                    once: true,
                });
                input.setSelectionRange(0, 0);
            }),
    );
    await field.evaluate((input: HTMLInputElement) => {
        input.setRangeText("letters", 0, 1, "end");
        input.dispatchEvent(
            new InputEvent("input", {
                inputType: "insertReplacementText",
                data: "letters",
                bubbles: true,
            }),
        );
    });
    await expect(field).toHaveValue("-41,0082");
    expect(await selection(field)).toEqual([0, 0]);
}
