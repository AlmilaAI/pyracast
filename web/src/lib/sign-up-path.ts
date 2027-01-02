/** An empty `plant` says that none was chosen; without one, a plant chosen earlier stays. */
export const signUpPath = (language: "en" | "tr", plant?: string) =>
    `/app/?signup=1&language=${language}${plant === undefined ? "" : `&plant=${encodeURIComponent(plant)}`}`;

export const chosenPlantKey = "pyracast.chosenPlant";
export const chosenPlantNameKey = "pyracast.chosenPlantName";

export function rememberChosenPlant(eic: string, name?: string) {
    // First, so that a refused write never leaves an earlier plant or its name behind.
    clearChosenPlant();
    try {
        window.sessionStorage.setItem(chosenPlantKey, eic);
        if (name) window.sessionStorage.setItem(chosenPlantNameKey, name);
    } catch {
        return;
    }
}

export function clearChosenPlant() {
    try {
        window.sessionStorage.removeItem(chosenPlantKey);
        window.sessionStorage.removeItem(chosenPlantNameKey);
    } catch {
        return;
    }
}
