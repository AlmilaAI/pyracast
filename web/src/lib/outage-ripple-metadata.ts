import { marketPages } from "./public-metadata";
import {
    trInstrumentMetadata,
    trInstrumentStructuredGraph,
} from "./tr-instrument-metadata";

export const outageRipplePath = marketPages.outageCalculator.path;
export const outageRippleUpdated = marketPages.outageCalculator.updated;
const outageRipplePublished = "2026-12-29";
export const outageRippleTitle = marketPages.outageCalculator.title;
export const outageRippleDescription = marketPages.outageCalculator.description;

export const outageRippleSources = [
    {
        title: "Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliği — madde 69/1 ve 71/3 (KGÜP son güncelleme ve TEİAŞ talimatı/kısıt kilidi)",
        url: "https://www.mevzuat.gov.tr/mevzuat?MevzuatNo=12985&MevzuatTur=7&MevzuatTertip=5",
    },
    {
        title: "EPİAŞ Gün İçi Piyasası 60 dakika kapanış duyurusu (1 Ekim 2018)",
        url: "https://www.epias.com.tr/tum-duyurular/piyasa-duyurulari/elektrik/gip/gun-ici-piyasasinda-fiziki-teslimattan-once-islem-yapilma-suresi-1-ekim-2018-pazartesi-gunu-saat-1500-itibariyle-60-dakikaya-dusurulecektir/",
    },
    {
        title: "Enerji Piyasalarında ve Çevresel Piyasalarda Şeffaflığa ve Piyasa Bozucu Davranışlara İlişkin Yönetmelik — madde 7 ve 8 (Resmî Gazete 14.02.2026, 33168)",
        url: "https://www.resmigazete.gov.tr/eskiler/2026/02/20260214-5.htm",
    },
    {
        title: "Şeffaflık ve Piyasa Bozucu Davranışlar Yönetmeliği yürürlük değişikliği (Resmî Gazete 23.05.2026, 33262)",
        url: "https://www.resmigazete.gov.tr/eskiler/2026/05/20260523-1.htm",
    },
    {
        title: "14967 sayılı EPDK Kurul Kararı — DBP asgari bildirim verileri, 1 saat süresi ve 30 MW / 50 MW eşikleri (Resmî Gazete 20.10.2026, 33406)",
        url: "https://www.resmigazete.gov.tr/eskiler/2026/10/20261020-11.pdf",
    },
    {
        title: "Elektrik Şebeke Yönetmeliği — madde 56 (iletime bağlı santrallerde zorunlu kaybın TEİAŞ'a bildirimi)",
        url: "https://www.mevzuat.gov.tr/mevzuat?MevzuatNo=19722&MevzuatTur=7&MevzuatTertip=5",
    },
] as const;

const outageRippleConfig = {
    path: outageRipplePath,
    title: outageRippleTitle,
    description: outageRippleDescription,
    published: outageRipplePublished,
    updated: outageRippleUpdated,
    sources: outageRippleSources,
} as const;

export function outageRippleMetadata() {
    return trInstrumentMetadata(outageRippleConfig);
}

export function outageRippleStructuredGraph() {
    return trInstrumentStructuredGraph(outageRippleConfig);
}
