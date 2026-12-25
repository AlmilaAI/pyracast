import { useTranslations } from "next-intl";
import { ForecastWait } from "./forecast-wait";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { useLabel } from "@/ui/vocabulary";

export function FirstEmail({
    wait,
}: {
    wait: components["schemas"]["FirstEmailWaitOutput"];
}) {
    const t = useTranslations("Reminders");
    const format = useFormat();
    const label = useLabel();
    return (
        <>
            {(wait.starts_on || !wait.reasons.length) && (
                <p className="fine" role="status">
                    {wait.starts_on
                        ? t("startsOn", { day: format.day(wait.starts_on) })
                        : label(
                              "NotificationDeliveryError",
                              "provisional_forecast",
                          )}
                </p>
            )}
            <ForecastWait reasons={wait.reasons} />
        </>
    );
}
