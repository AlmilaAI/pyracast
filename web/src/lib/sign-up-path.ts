export const signUpPath = (language: "en" | "tr", plant?: string) =>
    `/app/?signup=1&language=${language}${plant ? `&plant=${encodeURIComponent(plant)}` : ""}`;

export const chosenPlantKey = "pyracast.chosenPlant";
export const chosenPlantNameKey = "pyracast.chosenPlantName";

export function rememberChosenPlant(eic: string, name?: string) {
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
