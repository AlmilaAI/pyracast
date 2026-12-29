import type { Place } from "./solar";
import { normalizeTurkishSearch } from "./turkish-search";

const QUICK_TR: readonly (readonly [string, number, number])[] = [
    ["Konya", 37.87, 32.48],
    ["Şanlıurfa", 37.17, 38.79],
    ["Kayseri", 38.73, 35.49],
    ["Antalya", 36.91, 30.7],
    ["İzmir", 38.41, 27.14],
    ["Ankara", 39.92, 32.85],
    ["İstanbul", 41.01, 28.95],
    ["Van", 38.49, 43.38],
];

const mkTr = (name: string, latitude: number, longitude: number): Place => ({
    name,
    latitude,
    longitude,
    zone: "Europe/Istanbul",
});

export const trQuickHubs: readonly Place[] = QUICK_TR.map(([n, la, lo]) =>
    mkTr(n, la, lo),
);

export const konya: Place = trQuickHubs[0]!;

let cachedAll: Place[] | null = null;
let inflight: Promise<readonly Place[]> | null = null;
const byKey = new Map<string, Place>(
    trQuickHubs.map((p) => [normalizeTurkishSearch(p.name), p]),
);

function ingest(raw: Record<string, readonly number[]>): Place[] {
    if (cachedAll) return cachedAll;
    cachedAll = Object.entries(raw)
        .map(([n, c]) => mkTr(n, c[0]!, c[1]!))
        .sort((a, b) => a.name.localeCompare(b.name, "tr-TR"));
    for (const p of cachedAll) byKey.set(normalizeTurkishSearch(p.name), p);
    return cachedAll;
}

export function loadProvinces(): Promise<readonly Place[]> {
    if (cachedAll) return Promise.resolve(cachedAll);
    inflight ??= import("./provinces.json")
        .then((m) => ingest(m.default))
        .catch((err: unknown) => {
            inflight = null;
            throw err;
        });
    return inflight;
}

export function knownProvince(name: string): Place | null {
    return byKey.get(normalizeTurkishSearch(name)) ?? null;
}

export function province(name: string): Place {
    return knownProvince(name) ?? konya;
}

export const enSolarHubs: readonly Place[] = [
    ...(
        [
            ["Madrid", 40.42, -3.7, "Europe/Madrid"],
            ["Munich", 48.14, 11.58, "Europe/Berlin"],
            ["Milan", 45.46, 9.19, "Europe/Rome"],
            ["Amsterdam", 52.37, 4.9, "Europe/Amsterdam"],
            ["Athens", 37.98, 23.73, "Europe/Athens"],
            ["Paris", 48.86, 2.35, "Europe/Paris"],
            ["Berlin", 52.52, 13.4, "Europe/Berlin"],
            ["London", 51.51, -0.13, "Europe/London"],
        ] as const
    ).map(([name, latitude, longitude, zone]) => ({
        name,
        latitude,
        longitude,
        zone,
    })),
    konya,
    trQuickHubs[4]!,
];
