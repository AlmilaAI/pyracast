import { checkEic } from "./eic";
import {
    chosenPlantKey,
    chosenPlantNameKey,
    clearChosenPlant,
    rememberChosenPlant,
    signUpPath,
} from "./sign-up-path";

export { rememberChosenPlant, signUpPath };

type ChosenPlant = { eic: string; name?: string };

function checked(text: string | null) {
    const check = checkEic(text ?? "");
    return check.kind === "accepted" ? check.code : undefined;
}

function storedPlant(): ChosenPlant | undefined {
    try {
        const storage = window.sessionStorage;
        const eic = checked(storage.getItem(chosenPlantKey));
        const name = storage.getItem(chosenPlantNameKey) ?? undefined;
        return eic ? { eic, name } : undefined;
    } catch {
        return undefined;
    }
}

/**
 * The plant this tab brings to the app. An address that names a plant, or none, replaces an
 * earlier choice, and its code is checked here: a form may send any text.
 */
export function readChosenPlant(): ChosenPlant | undefined {
    if (typeof window === "undefined") return undefined;
    const stored = storedPlant();
    const asked = new URLSearchParams(window.location.search).get("plant");
    if (asked === null) return stored;
    const eic = checked(asked);
    if (eic && eic === stored?.eic) return stored;
    if (!eic) clearChosenPlant();
    else rememberChosenPlant(eic);
    return eic ? { eic } : undefined;
}

export function takeChosenPlant(): string | undefined {
    const eic = storedPlant()?.eic;
    clearChosenPlant();
    return eic;
}
