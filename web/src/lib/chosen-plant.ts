import { checkEic } from "./eic";

export const signUpPath = (language: "en" | "tr") =>
    "/app/?signup=1&language=" + language;

const storageKey = "pyracast.chosenPlant";

export function rememberChosenPlant(eic: string) {
    try {
        window.sessionStorage.setItem(storageKey, eic);
    } catch {
        return;
    }
}

export function takeChosenPlant(): string | undefined {
    try {
        const storage = window.sessionStorage;
        const eic = storage.getItem(storageKey);
        if (eic === null) return undefined;
        storage.removeItem(storageKey);
        const checked = checkEic(eic);
        return checked.kind === "accepted" ? checked.code : undefined;
    } catch {
        return undefined;
    }
}
