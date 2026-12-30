import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import type {
    ImbalancePricingCase,
    ImbalanceSettlement,
} from "@/lib/imbalance";
import tr from "@/features/public-site/imbalance-calculator.tr.json";
import plants from "@/features/public-site/kupst-calculator.tr.json";
import { priceIssue } from "@/lib/content/price-message";
import type { View } from "./model";

export const lira = (value: number) =>
    Number.isInteger(value) ? `${decimal(value)}\u00a0TL` : money(value);
export const amountOf = (value: number | null) =>
    value === null ? "—" : lira(value);

const plantName = ({ plant }: View) => plants.kinds[plant.kind].name;

export function noticesOf(view: View) {
    const { seller, deviation, rules, needsDirection, priced, problems } = view;
    const hiddenProblem =
        problems.dayAheadPrice ||
        problems.systemMarginalPrice ||
        (seller && problems.planMwh);
    return [
        seller &&
            priced &&
            view.settlement.netLoss === null &&
            priceIssue[view.settlement.pricingCase],
        hiddenProblem && "“Değiştir” bölümündeki hatalı değeri düzeltin.",
        seller &&
            needsDirection &&
            "PTF ve SMF eşit. “Değiştir” bölümünde sistem yönünü seçin.",
        !priced &&
            !hiddenProblem &&
            !needsDirection &&
            "Fiyat eksik. “Değiştir” bölümünde PTF ve SMF'yi girin.",
        !deviation && "Bu gün için sapma bedeli oranı eksik.",
        seller &&
            // A provisional stepped formula shows as two amounts, where they differ.
            Object.values({
                ...rules,
                formula:
                    rules.formula.formula === "stepped"
                        ? undefined
                        : rules.formula,
            }).some((rate) => rate?.isFinal === false) &&
            "Dengesizlik hesabı kesinleşmedi.",
        deviation &&
            Object.values({ ...deviation, ...deviation.limits }).some(
                (rate) => "isFinal" in rate && rate.isFinal === false,
            ) &&
            "Sapma bedeli kesinleşmedi.",
    ].filter((notice) => typeof notice === "string");
}

export function lineOf(view: View) {
    const { seller, priced, unit, otherUnit, needsDirection } = view;
    if (!seller)
        return "Lisanssız GES piyasada satış yapamaz. Dengesizlik, satışı yapan tedarik şirketine veya toplayıcıya yazılır. Çekişi üretimden düşmeyin.";
    if (needsDirection) return null;
    if (!priced) return "Fiyatlar girilince iki yönün bedeli burada görünür.";
    const side = (name: string, at: "short" | "long") =>
        `${energy(1)} ${name} ${amountOf(unit[at])}${
            view.unconfirmed[at]
                ? ` (kesinleşmedi; eşiksiz ${amountOf(otherUnit![at])})`
                : ""
        }`;
    return `${side("eksik", "short")}, ${side("fazla", "long")}`;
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

export function paymentOf({ settlement: s, unconfirmed }: View) {
    if (s.netLoss === null) return priceIssue[s.pricingCase];
    const text = statementOf(s);
    return unconfirmed.hour ? `Eşikli metin (kesinleşmedi): ${text}` : text;
}

function statementOf(s: ImbalanceSettlement) {
    if (s.kind === "balanced")
        return "Satışla üretim eşit; bildirimde dengesizlik satırı çıkmaz. KÜPST ayrı satırdadır.";
    if (!s.billedMwh)
        return "Farkın tamamı grup sınırı içinde kaldı; bireysel dengesizlik satırı çıkmaz. KÜPST ayrı satırdadır.";
    const statement = s.inGroup
        ? "Grup sorumlusunun bildiriminde"
        : "Bildirimde";
    const seen = s.inGroup ? "yer alır" : "görürsünüz";
    const scope = s.inGroup
        ? `grup sınırı dışındaki ${energy(s.billedMwh)}`
        : `bu ${energy(s.billedMwh)}`;
    const epias = lira(s.epiasAmount);
    const sale = lira(s.dayAheadAmount);
    const loss = lira(s.netLoss);
    if (s.kind === "negative")
        return `${statement} ${scope} için ${epias} borç ${seen}. Aynı enerjinin PTF karşılığı ${sale}; kaybınız aradaki ${loss}. KÜPST ayrı satırdadır.`;
    if (s.epiasDirection === "takes")
        return `${statement} ${scope} için ${epias} borç ${seen}. PTF ile satılsaydı geliriniz ${sale} olurdu; toplam kaybınız ${loss}. KÜPST ayrı satırdadır.`;
    return `${statement} ${scope} için ${epias} alacak ${seen}. PTF ile satılsaydı geliriniz ${sale} olurdu; kaybınız aradaki ${loss}. KÜPST ayrı satırdadır.`;
}

export function summaryOf(view: View) {
    const { day, label, seller, read, loss, cost, total, settlement } = view;
    const { soldMwh, producedMwh, planMwh } = read;
    const { ruleDate, other } = view;
    return [
        `${plantName(view)} · ${formatDay("tr", day)} · ${label}`,
        ...(ruleDate === day ? [] : [`Kurallar: ${formatDay("tr", ruleDate)}`]),
        `${seller ? `Satış ${energy(soldMwh)}, ` : ""}üretim ${energy(producedMwh)}, plan ${energy(planMwh)}`,
        `PTF ${energyPrice(read.dayAheadPrice)}, SMF ${energyPrice(read.systemMarginalPrice)}, ${tr.directions[read.direction]}`,
        ...(settlement.inGroup
            ? [
                  `Grup sınırı ${percent(view.rules.groupLimit.value)}, sınır dışında ${energy(settlement.billedMwh)}`,
              ]
            : []),
        ...(seller && settlement.netLoss === null
            ? [priceIssue[settlement.pricingCase]]
            : []),
        ...(seller ? [`Dengesizlik ${amountOf(loss)}`] : []),
        `KÜPST ${amountOf(cost)}`,
        ...(total === null ? [] : [`Toplam ${lira(total)}`]),
        ...(other
            ? [
                  `Kesinleşmedi: yukarıdaki tutar eşikli metne göre. Eşiksiz metinde dengesizlik ${amountOf(other.loss)}${other.total === null ? "" : `, toplam ${lira(other.total)}`}.`,
              ]
            : []),
    ].join("\n");
}
