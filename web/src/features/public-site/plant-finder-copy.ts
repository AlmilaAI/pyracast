import type { PublicLanguage } from "./home-copy";

export type PlantFinderCopy = Readonly<{
    label: string;
    placeholder: string;
    clear: string;
    countUnit: string;
    notListed: string;
    approvedNote: string;
    showHistory: string;
    trialNote: string;
    startTrial: string;
}>;

export const plantFinderCopy: Readonly<
    Record<PublicLanguage, PlantFinderCopy>
> = {
    tr: {
        label: "Santralinizi bulun",
        placeholder: "Santral adı veya EIC kodu",
        clear: "Temizle",
        countUnit: "santral",
        notListed: "Listede yok mu? Hesap açın",
        approvedNote:
            "Santraliniz onaylanınca geçmiş günler için tahminimizi, gerçek üretiminizi ve varsa ilk KGÜP’ünüzü saat saat karşılaştırabilirsiniz.",
        showHistory: "Geçmiş günlerimi göster",
        trialNote: "Ücretsiz deneme, taahhüt yok.",
        startTrial: "Ücretsiz deneyin",
    },
    en: {
        label: "Find your plant in Türkiye",
        placeholder: "Plant name or EIC code",
        clear: "Clear",
        countUnit: "plants",
        notListed: "Not listed? Create an account",
        approvedNote:
            "Once your plant is approved, compare forecasts, actual output and your first filed schedule, where available, hour by hour.",
        showHistory: "See my plant’s history",
        trialNote: "Free trial, no commitment.",
        startTrial: "Start free trial",
    },
};
