import {
    trInstrumentMetadata,
    trInstrumentStructuredGraph,
} from "./tr-instrument-metadata";

export const clippingLabPath = "/tr/hesapla/kirpma/";
export const clippingLabUpdated = "2026-12-30";
const clippingLabPublished = "2026-12-29";
export const clippingLabTitle =
    "DC/AC oranı ve kırpma: bulut üretimden ne götürür?";
export const clippingLabDescription =
    "Panel gücü inverter sınırını aşıyorsa öğle bulutunun ne kadarını kırpılan gücün karşıladığını ve sayaçta kaç MWh kaybolduğunu görün.";

export const clippingLabSources = [
    {
        title: "IEA PVPS Task 16 — Solar resource and forecasting verification",
        url: "https://iea-pvps.org/research-tasks/solar-resource-for-high-penetration-and-large-scale-applications/",
    },
    {
        title: "PVsyst — Physical models and inverter operating limits",
        url: "https://www.pvsyst.com/help/physical-models-used/time-definition-in-pvsyst.html",
    },
] as const;

const clippingLabConfig = {
    path: clippingLabPath,
    title: clippingLabTitle,
    description: clippingLabDescription,
    published: clippingLabPublished,
    updated: clippingLabUpdated,
    sources: clippingLabSources,
} as const;

export function clippingLabMetadata() {
    return trInstrumentMetadata(clippingLabConfig);
}

export function clippingLabStructuredGraph() {
    return trInstrumentStructuredGraph(clippingLabConfig);
}
