import { useTranslations } from "next-intl";
import { useLabel } from "@/ui/vocabulary";
import type { NamedOutage } from "./model";

// An outage without a title is called by its kind.
export function useOutageTitle() {
    const t = useTranslations("PriceStops");
    const label = useLabel();
    return ({ title, kind }: NamedOutage) =>
        title || (kind === "price" ? t("stop") : label("IncidentKind", kind));
}
