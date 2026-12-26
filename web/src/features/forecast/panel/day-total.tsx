import { Children, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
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

export function DayTotals({
    totals,
    labelled = false,
    children,
}: {
    totals: readonly { label: string; value: number | null | undefined }[];
    labelled?: boolean;
    children?: ReactNode;
}) {
    const format = useFormat();
    const units = usePlantUnits();
    if (!totals.length && !Children.toArray(children).length) return null;
    return (
        <div className="day-totals">
            {totals.map(({ label, value }) => (
                <p className="day-total" key={label}>
                    <span className={labelled ? undefined : "sr-only"}>
                        {label}
                    </span>
                    <strong>
                        {format.summary(value, units)}
                        {"\u00a0"}
                        <small>{units.energy}</small>
                    </strong>
                </p>
            ))}
            {children}
        </div>
    );
}
