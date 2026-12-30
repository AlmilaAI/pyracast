import type { PublicLanguage } from "./home-copy";

export type PlantFinderCopy = Readonly<{
    label: string;
    placeholder: string;
    clear: string;
    countUnit: string;
    notListed: string;
    approvedNote: string;
    showHistory: string;
    startTrial: string;
}>;

export const plantFinderCopy: Readonly<
    Record<PublicLanguage, PlantFinderCopy>
> = {
    tr: {
        label: "Santralinizi bulun",
        placeholder: "Lisanslı santral adı veya EIC kodu",
        clear: "Temizle",
        countUnit: "santral",
        notListed: "Lisanssız veya listede yok mu? Hesap açın",
        approvedNote:
            "Santraliniz onaylanınca geçmiş günler için tahminimizi, üretiminizi ve varsa KGÜP’ünüzü saat saat karşılaştırabilirsiniz.",
        showHistory: "Hesap açın",
        startTrial: "Hesap açın",
    },
    en: {
        label: "Find your plant in Türkiye",
        placeholder: "Licensed plant name or EIC code",
        clear: "Clear",
        countUnit: "plants",
        notListed: "Unlicensed or not listed? Create an account",
        approvedNote:
            "Once your plant is approved, compare forecasts, output and your KGÜP (production plan), where available, hour by hour.",
        showHistory: "Create an account",
        startTrial: "Create an account",
    },
};
