import { checkEic } from "./eic";
import {
    chosenPlantKey,
    chosenPlantNameKey,
    rememberChosenPlant,
    signUpPath,
} from "./sign-up-path";

export { rememberChosenPlant, signUpPath };

export function takeChosenPlant(): string | undefined {
    try {
        const storage = window.sessionStorage;
        const eic = storage.getItem(chosenPlantKey);
        if (eic === null) return undefined;
        storage.removeItem(chosenPlantKey);
        storage.removeItem(chosenPlantNameKey);
        const checked = checkEic(eic);
        return checked.kind === "accepted" ? checked.code : undefined;
    } catch {
        return undefined;
    }
}
