export type Plant = { name: string; province: string; eic: string };
function key(value: string) {
    return value
        .toLocaleLowerCase("tr")
        .replaceAll("ı", "i")
        .normalize("NFD")
        .replace(/\p{Mark}/gu, "")
        .trim();
}
export function matchPlants(plants: Plant[], query: string) {
    const needle = key(query);
    return plants.filter(
        ({ name, eic }) =>
            key(name).includes(needle) || key(eic).includes(needle),
    );
}
