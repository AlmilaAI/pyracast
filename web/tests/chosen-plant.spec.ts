import { expect, test } from "@playwright/test";
import { clearChosenPlant } from "../src/lib/sign-up-path";
import { rememberChosenPlant, takeChosenPlant } from "../src/lib/chosen-plant";

function installWindow(window: object) {
    Object.defineProperty(globalThis, "window", {
        value: window,
        configurable: true,
    });
}

test.beforeEach(() => {
    const values = new Map<string, string>();
    installWindow({
        sessionStorage: {
            getItem: (key: string) => values.get(key) ?? null,
            setItem: (key: string, value: string) => values.set(key, value),
            removeItem: (key: string) => values.delete(key),
        },
    });
});

test.afterEach(() => {
    Reflect.deleteProperty(globalThis, "window");
});

test("the most recent remembered plant can be taken only once", () => {
    rememberChosenPlant("40W0000000123055");
    rememberChosenPlant("40W0000000137661");
    expect(takeChosenPlant()).toBe("40W0000000137661");
    expect(takeChosenPlant()).toBeUndefined();
});

test("a remembered plant with a wrong check digit is deleted", () => {
    rememberChosenPlant("40W0000000123056");
    expect(takeChosenPlant()).toBeUndefined();
    expect(window.sessionStorage.getItem("pyracast.chosenPlant")).toBeNull();
});

test("a refusal to access session storage skips remembering a plant", () => {
    installWindow({
        get sessionStorage(): never {
            throw new DOMException("Access denied", "SecurityError");
        },
    });
    expect(() => rememberChosenPlant("40W0000000123055")).not.toThrow();
    expect(() => clearChosenPlant()).not.toThrow();
    expect(takeChosenPlant()).toBeUndefined();
});

test("a refused write leaves neither an earlier plant nor its name", () => {
    for (const refused of [
        "pyracast.chosenPlant",
        "pyracast.chosenPlantName",
    ]) {
        rememberChosenPlant("40W0000000123047", "Old Plant");
        const { sessionStorage } = window;
        installWindow({
            sessionStorage: {
                ...sessionStorage,
                setItem(key: string, value: string) {
                    if (key === refused)
                        throw new DOMException("Full", "QuotaExceededError");
                    sessionStorage.setItem(key, value);
                },
            },
        });
        rememberChosenPlant("40W0000000123055", "New Plant");
        installWindow({ sessionStorage });
        expect(sessionStorage.getItem("pyracast.chosenPlantName")).toBeNull();
        expect(sessionStorage.getItem("pyracast.chosenPlant")).toBe(
            refused === "pyracast.chosenPlant" ? null : "40W0000000123055",
        );
    }
});

test("clearChosenPlant removes both stored EIC and plant name", () => {
    rememberChosenPlant("40W0000000123055", "Konya GES");
    clearChosenPlant();
    expect(window.sessionStorage.getItem("pyracast.chosenPlant")).toBeNull();
    expect(
        window.sessionStorage.getItem("pyracast.chosenPlantName"),
    ).toBeNull();
    expect(takeChosenPlant()).toBeUndefined();
});
