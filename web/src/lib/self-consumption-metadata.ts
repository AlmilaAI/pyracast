import { marketPages } from "./public-metadata";
import {
    trInstrumentMetadata,
    trInstrumentStructuredGraph,
} from "./tr-instrument-metadata";

export const selfConsumptionPath = marketPages.selfConsumptionCalculator.path;
export const selfConsumptionUpdated =
    marketPages.selfConsumptionCalculator.updated;
const selfConsumptionPublished = "2026-12-29";
export const selfConsumptionTitle = marketPages.selfConsumptionCalculator.title;
export const selfConsumptionDescription =
    marketPages.selfConsumptionCalculator.description;

export const selfConsumptionSources = [
    {
        title: "Elektrik Piyasasında Lisanssız Elektrik Üretim Yönetmeliği (güncel metin)",
        url: "https://www.mevzuat.gov.tr/File/GeneratePdf?mevzuatNo=31502&mevzuatTertip=5&mevzuatTur=KurumVeKurulusYonetmeligi",
    },
    {
        title: "15129 sayılı EPDK Kurul Kararı — tüketim birleştirme ve kojenerasyon esasları (Resmî Gazete 23.12.2026, 33469)",
        url: "https://www.resmigazete.gov.tr/eskiler/2026/12/20261223-12.pdf",
    },
] as const;

const selfConsumptionConfig = {
    path: selfConsumptionPath,
    title: selfConsumptionTitle,
    description: selfConsumptionDescription,
    published: selfConsumptionPublished,
    updated: selfConsumptionUpdated,
    sources: selfConsumptionSources,
} as const;

export function selfConsumptionMetadata() {
    return trInstrumentMetadata(selfConsumptionConfig);
}

export function selfConsumptionStructuredGraph() {
    return trInstrumentStructuredGraph(selfConsumptionConfig);
}
