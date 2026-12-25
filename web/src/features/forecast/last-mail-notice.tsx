import { useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { shiftDay } from "@/lib/format/time";
import { contactEmail } from "@/lib/public-metadata";
import { ContactText } from "@/ui/contact-email";

export function LastMailNotice({
    lastMail,
}: {
    lastMail: Forecast["last_mail"];
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    if (!lastMail) return null;
    const day = format.weekdayDay(lastMail.day);
    if (lastMail.state === "trial")
        return <p className="fine">{t("lastMailTrial", { day })}</p>;
    if (lastMail.state === "goes_on")
        return <p className="notice">{t("lastMailGoesOn", { day })}</p>;
    return (
        <p className="notice warning">
            <ContactText
                text={t("lastMailEnds", {
                    day,
                    nextDay: format.weekdayDay(shiftDay(lastMail.day, 1)),
                    contact: contactEmail,
                })}
            />
        </p>
    );
}
