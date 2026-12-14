import { useLocale, useTranslations } from "next-intl";

export function Cutoff({ time, lead }: { time?: string; lead?: string }) {
    const locale = useLocale();
    const t = useTranslations("OutageTiming");
    return (
        <p className="fine">
            {[
                lead,
                time &&
                    t("cutoffHelp", {
                        time: locale === "tr" ? time.replace(":", ".") : time,
                    }),
            ]
                .filter(Boolean)
                .join(" ")}
        </p>
    );
}
