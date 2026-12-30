import type { PriceLimits } from "@/lib/market-rules";

export function PriceSources({ limits }: { limits: PriceLimits }) {
    const decisions = new Map(
        [
            limits.priceFloor,
            limits.priceCeiling,
            limits.balancingPriceCeiling,
        ].map(({ source }) => [source.url, source.title]),
    );
    return (
        <p>
            Fiyat sınırları ·{" "}
            {Array.from(decisions, ([url, title], i) => (
                <span key={url}>
                    {i > 0 && " · "}
                    <a href={url}>{title}</a>
                </span>
            ))}
        </p>
    );
}
