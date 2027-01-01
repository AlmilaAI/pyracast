import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";

export function MissingCell() {
    const interval = useTranslations("ForecastIntervals");
    return (
        <>
            <span aria-hidden="true">{MISSING}</span>
            <span className="sr-only">{interval("data_unavailable")}</span>
        </>
    );
}
