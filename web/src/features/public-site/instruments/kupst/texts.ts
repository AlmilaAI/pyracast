import { energy, energyPrice, money, percent } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import copy from "@/features/public-site/kupst-calculator.tr.json";
import { forecastCentre, type View } from "./model";

export function lineOf(view: View): string {
    const { charge, total, example, show } = view;
    if (show === "example") {
        const { mode, centre } = example.cloud;
        if (!total) return "Fark tolerans içinde kaldı, KÜPST çıkmaz.";
        if (mode === "surprise")
            return "Plan açık havaya göreydi, bulut geldi. Eksiğin toleransı aşan kısmı ücretli.";
        if (mode === "absent")
            return "Plan bulut bekliyordu, hava açık kaldı. Fazla üretim de ücretli.";
        return centre >= forecastCentre + 1.5
            ? "Plan bulutu sabah bekliyordu, bulut öğleden sonra geldi. Sabahın fazlası da öğleden sonranın eksiği de ücretli."
            : "Bulut planlanan saatte gelmedi. Fazla da eksik de ücretli.";
    }
    if (!charge.deviationMwh) return "Üretim planla aynı, KÜPST çıkmaz.";
    const side = charge.producedMwh < charge.planMwh ? "altında" : "üstünde";
    const miss = `Üretim planın ${energy(charge.deviationMwh)} ${side}.`;
    return charge.beyondToleranceMwh
        ? `${miss} ${energy(charge.toleranceMwh)} tolerans içinde, kalan ${energy(charge.beyondToleranceMwh)} ücretli.`
        : `${miss} Fark tolerans içinde, KÜPST çıkmaz.`;
}

export function priceNote({
    day,
    show,
    typedPrices,
    priced,
    netDraw,
}: View): string {
    if (netDraw) return copy.problems.negativeProduction;
    if (!priced) return "PTF ve SMF'yi girin.";
    if (show === "example")
        return `örnek santral, ${formatDay("tr", day)} fiyatları`;
    return typedPrices
        ? `${formatDay("tr", day)} kuralları, sizin fiyatlarınız`
        : `${formatDay("tr", day)} fiyatları`;
}

export function summaryOf({ charge, plant, rules, day, label }: View): string {
    return [
        `${copy.kinds[plant.kind].name} · ${formatDay("tr", day)} · ${label}`,
        `Plan ${energy(charge.planMwh)}, üretim ${energy(charge.producedMwh)}`,
        `PTF ${energyPrice(charge.dayAheadPrice)}, SMF ${energyPrice(charge.systemMarginalPrice)}`,
        `Tolerans ${percent(rules.tolerance.value)}, aşım ${energy(charge.beyondToleranceMwh)}`,
        `${energy(charge.beyondToleranceMwh)} × ${energyPrice(charge.price)} × ${percent(rules.coefficient.value)} = ${money(charge.amount)}`,
    ].join("\n");
}
