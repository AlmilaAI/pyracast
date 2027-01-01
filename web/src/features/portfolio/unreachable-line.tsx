import { useTranslations } from "next-intl";
import {
    useUnreachable,
    useUnreachableTitle,
} from "@/features/workspace/unreachable";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";

export function UnreachableLine({ tenantId }: { tenantId: number }) {
    const t = useTranslations("UnreachableAddresses");
    const title = useUnreachableTitle();
    const cards = useUnreachable(tenantId).data?.addresses;
    const first = cards?.[0];
    if (!first) return null;
    return (
        <p className="notice">
            {cards.length === 1
                ? title(first)
                : t("several", {
                      count: cards.flatMap((card) => card.came_back).length,
                  })}
            {". "}
            <AppLink href={routes.members(tenantId)}>{t("decide")}</AppLink>
        </p>
    );
}
