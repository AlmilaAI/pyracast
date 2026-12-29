import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import type { ImbalancePricingCase } from "@/lib/imbalance";
import tr from "@/features/public-site/imbalance-calculator.tr.json";
import plants from "@/features/public-site/kupst-calculator.tr.json";
import type { View } from "./model";

export const lira = (value: number) =>
    Number.isInteger(value) ? `${decimal(value)}\u00a0TL` : money(value);
export const amountOf = (value: number | null) =>
    value === null ? "—" : lira(value);

const plantName = ({ plant }: View) => plants.kinds[plant.kind].name;

export function priceNote({
    day,
    known,
    seller,
    read,
    needsDirection,
    priced,
}: View) {
    if (seller && needsDirection)
        return "PTF ve SMF eşit. “Fiyatı, tarihi ve santrali değiştir” bölümünde sistem yönünü seçin.";
    if (!priced && !needsDirection) return "PTF ve SMF'yi girin.";
    const prices = `PTF\u00a0${decimal(read.dayAheadPrice)}, SMF\u00a0${energyPrice(read.systemMarginalPrice)}`;
    return known
        ? `${formatDay("tr", day)}: ${prices}`
        : `${formatDay("tr", day)} kuralları, ${prices}`;
}

export function noticesOf(view: View) {
    const { seller, deviation, settlement, rules } = view;
    return [
        seller && "Dengesizlik satışınıza, KÜPST planınıza bakar.",
        seller && "Talimat ve frekans hizmeti olmayan saat içindir.",
        settlement.inGroup &&
            "Gruptaki payınızı sözleşmeniz belirler. Hesap, şebekeden çekişi olmayan santral içindir.",
        !deviation && "Bu gün için sapma bedeli oranı eksik.",
        seller &&
            Object.values(rules).some((rate) => rate.isFinal === false) &&
            "Dengesizlik hesabı kesinleşmedi.",
        deviation &&
            Object.values(deviation).some((rate) => rate.isFinal === false) &&
            "Sapma bedeli kesinleşmedi.",
    ].filter((notice) => notice !== false);
}

export function lineOf({ seller, priced, unit, needsDirection }: View) {
    if (!seller)
        return "Lisanssız GES piyasada satış yapamaz. Dengesizlik, satışı yapan tedarik şirketine veya toplayıcıya yazılır. Çekişi üretimden düşmeyin.";
    if (needsDirection) return null;
    if (!priced) return "Fiyatlar girilince iki yönün bedeli burada görünür.";
    return `${energy(1)} eksik ${lira(unit.short)}, ${energy(1)} fazla ${lira(unit.long)}`;
}

const bases: Record<ImbalancePricingCase, string> = {
    none: "",
    negativeStandard: "Yüksek fiyat",
    negativeFloor: "Eşik fiyat",
    negativeCeiling: "Artırılmış tavan",
    positiveStandard: "Düşük fiyat",
    positiveLowPrice: "Ucuz saat borcu",
};

export function baseOf(pricingCase: ImbalancePricingCase, dayAhead: boolean) {
    const name = bases[pricingCase];
    return pricingCase.endsWith("Standard")
        ? `${name}: ${dayAhead ? "PTF" : "SMF"}`
        : name;
}

export function paymentOf({ settlement: s }: View) {
    if (s.kind === "balanced") return "Satışla üretim eşit, bedel çıkmaz.";
    if (!s.billedMwh) return "Farkın tamamı grup sınırı içinde kaldı.";
    const what = `EPİAŞ bu ${energy(s.billedMwh)} için ${lira(s.epiasAmount)}`;
    const sale = lira(s.dayAheadAmount);
    if (s.kind === "negative")
        return `${what} alır, siz onu ${sale}'ye satmıştınız.`;
    return `${what} ${s.epiasDirection === "takes" ? "alır" : "öder"}, PTF'den satılsaydı ${sale} ederdi.`;
}

export function summaryOf(view: View) {
    const { day, label, seller, read, loss, cost, total, settlement } = view;
    const { soldMwh, producedMwh, planMwh } = read;
    return [
        `${plantName(view)} · ${formatDay("tr", day)} · ${label}`,
        `${seller ? `Satış ${energy(soldMwh)}, ` : ""}üretim ${energy(producedMwh)}, plan ${energy(planMwh)}`,
        `PTF ${energyPrice(read.dayAheadPrice)}, SMF ${energyPrice(read.systemMarginalPrice)}, ${tr.directions[read.direction]}`,
        ...(settlement.inGroup
            ? [
                  `Grup sınırı ${percent(view.rules.groupLimit.value)}, sınır dışında ${energy(settlement.billedMwh)}`,
              ]
            : []),
        ...(seller ? [`Dengesizlik ${amountOf(loss)}`] : []),
        `KÜPST ${amountOf(cost)}`,
        ...(total === null ? [] : [`Toplam ${lira(total)}`]),
    ].join("\n");
}
