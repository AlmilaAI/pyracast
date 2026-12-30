import { useTranslations } from "next-intl";

/** Marks an hour in which a plant that is paid the market price earned nothing. */
export function ZeroPrice() {
    const t = useTranslations("ForecastPerformance");
    return (
        <span>
            <span className="sr-only">{t("price")} </span>
            {t("zero_price")}
        </span>
    );
}
