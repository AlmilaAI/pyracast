import { useTranslations } from "next-intl";

export function Cutoff({ time, lead }: { time?: string; lead?: string }) {
    const t = useTranslations("OutageTiming");
    return (
        <p className="fine">
            {[lead, time && t("cutoffHelp", { time })]
                .filter(Boolean)
                .join(" ")}
        </p>
    );
}
