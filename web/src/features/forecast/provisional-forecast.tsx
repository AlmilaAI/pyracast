import { useTranslations } from "next-intl";
import { Notice } from "@/ui/ui";

export function ProvisionalForecastNotice({
    recordDays,
}: {
    recordDays: number | null | undefined;
}) {
    const t = useTranslations("Forecast");
    if (recordDays == null) return null;
    return (
        <div data-provisional-forecast>
            <Notice>{t("provisionalForecast", { days: recordDays })}</Notice>
        </div>
    );
}
