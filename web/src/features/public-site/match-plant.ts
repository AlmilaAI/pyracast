export type Plant = { name: string; province: string; eic: string };
const key = (value: string) =>
    value
        .toLocaleLowerCase("tr")
        .replaceAll("ı", "i")
        .normalize("NFD")
        .replace(/\p{Mark}/gu, "")
        .replace(/[^\p{L}\p{N}]+/gu, " ")
        .trim();
const joined = (value: string) => value.replaceAll(" ", "");

/** Plants with the text as typed, whatever separates its parts, or else with each of its words. */
export function matchPlants(plants: Plant[], query: string) {
    const typed = key(query);
    const entries = plants.map((plant) => {
        const { name, province, eic } = plant;
        return {
            plant,
            text: key(`${name} ${province} ${eic}`),
            codes: [name, eic].map((value) => joined(key(value))),
        };
    });
    const exact = entries.filter(
        ({ text, codes }) =>
            text.includes(typed) ||
            codes.some((code) => code.includes(joined(typed))),
    );
    const words = typed.split(" ");
    const found =
        exact.length > 0
            ? exact
            : entries.filter(({ text }) =>
                  words.every((word) => text.includes(word)),
              );
    return found.map(({ plant }) => plant);
}
