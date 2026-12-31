import type { PriceLimits } from "@/lib/market-rules";
import { decimal } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";

export const priceIssue = {
    price_out_of_range: "Piyasa fiyatı sınır dışında. Fiyatları kontrol edin.",
};

export function priceMessage(field: string, limits: PriceLimits) {
    const smf = field === "systemMarginalPrice";
    const high = smf ? limits.balancingPriceCeiling : limits.priceCeiling;
    const until =
        high.validUntil &&
        `; ${formatDay("tr", high.validUntil)} sonrası için tarihi değiştirin`;
    return `${smf ? "SMF" : "PTF"} için ${decimal(limits.priceFloor.value)} ile ${decimal(high.value)} TL/MWh arasında bir fiyat girin${until ?? ""}.`;
}
