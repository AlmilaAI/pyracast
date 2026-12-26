import provinces from "./provinces.json";
import type { Place } from "./solar";
export function province(name: string): Place {
    const [latitude, longitude] =
        provinces[name as keyof typeof provinces] ?? provinces.Konya;
    return {
        name,
        latitude: latitude!,
        longitude: longitude!,
        zone: "Europe/Istanbul",
    };
}
export const konya = province("Konya");
