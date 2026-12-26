import { writeFileSync } from "node:fs";
import catalog from "../../src/pyracast/plants/known_plants/known_plants.json" with { type: "json" };
import { checkEic, outsideMarket } from "../src/lib/eic";

export const output = new URL(
    "../src/features/public-site/licensed-plants.json",
    import.meta.url,
);

const byName = new Intl.Collator("tr");

export function generateLicensedPlants() {
    const plants = catalog.plants.flatMap(
        ({ eic, name, province, production_start, sources }) =>
            province &&
            production_start &&
            production_start <= catalog.as_of &&
            sources.includes("EPİAŞ directory") &&
            !outsideMarket(eic) &&
            checkEic(eic).kind === "accepted"
                ? [{ eic, name, province }]
                : [],
    );
    plants.sort((a, b) => byName.compare(a.name, b.name));
    return JSON.stringify(plants, null, 4) + "\n";
}

if (import.meta.main) writeFileSync(output, generateLicensedPlants());
