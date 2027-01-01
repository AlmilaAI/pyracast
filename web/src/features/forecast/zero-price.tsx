import { useTranslations } from "next-intl";

export function ZeroPrice({ price = 0 }: { price?: number }) {
    const t = useTranslations("ForecastPerformance");
    return (
        <span>
            <span className="sr-only">{t("price")} </span>
            {price === 0 ? t("zero_price") : t("rejectedPrice", { price })}
        </span>
    );
}
