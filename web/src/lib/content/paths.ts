export const instrumentSlugs = {
    "kupst-instrument": "kupst-nedir",
    "imbalance-instrument": "enerji-dengesizligi",
    "kgup-instrument": "kgup",
} as const;

export type InstrumentName = keyof typeof instrumentSlugs;

export const kupstPath = "/tr/hesapla/kupst/";
export const legacyKupstPath = `/tr/rehber/${instrumentSlugs["kupst-instrument"]}/`;

export function guidePath(slug: string): string {
    return slug === instrumentSlugs["kupst-instrument"]
        ? kupstPath
        : `/tr/rehber/${slug}/`;
}
