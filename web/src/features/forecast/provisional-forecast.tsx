import { useTranslations } from "next-intl";
import { Notice } from "@/ui/ui";

export function ProvisionalForecastNotice({
    recordDays,
    comingDay = false,
}: {
    recordDays: number | null | undefined;
    comingDay?: boolean;
}) {
    const t = useTranslations("Forecast");
    if (recordDays == null) return null;
    return (
        <div data-provisional-forecast>
            <Notice>
                {t("provisionalForecast", { days: recordDays })}
                {comingDay && ` ${t("forecastEmailLater")}`}
            </Notice>
        </div>
    );
}
