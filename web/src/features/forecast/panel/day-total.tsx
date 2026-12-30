import { useTranslations } from "next-intl";
import { Notice } from "@/ui/ui";

export function DayFigureNotice({
    noDaylight,
    partial,
}: {
    noDaylight: boolean;
    partial: boolean;
}) {
    const t = useTranslations("Forecast");
    if (noDaylight)
        return <p className="fine">{t("no_daylight_on_this_date")}</p>;
    return partial ? (
        <Notice>{t("some_forecast_data_is_missing")}</Notice>
    ) : null;
}
