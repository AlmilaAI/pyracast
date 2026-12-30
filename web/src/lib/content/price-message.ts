import type { PriceLimits } from "@/lib/market-rules";
import { decimal } from "@/lib/content/figures";

export const priceIssue = {
    ambiguous_ceiling:
        "Açığa hangi tavan fiyatın uygulanacağı belirsiz. Dengesizlik bedeli hesaplanamadı.",
    price_out_of_range: "Piyasa fiyatı sınır dışında. Fiyatları kontrol edin.",
};

export function priceMessage(field: string, limits: PriceLimits) {
    const smf = field === "systemMarginalPrice";
    const high = smf ? limits.balancingPriceCeiling : limits.priceCeiling;
    return `${smf ? "SMF" : "PTF"} için ${decimal(limits.priceFloor.value)} ile ${decimal(high.value)} TL/MWh arasında bir fiyat girin.`;
}
