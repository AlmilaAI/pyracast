import { useTranslations } from "next-intl";
import { useNavigate } from "@/lib/leave-guard";
import { routes } from "@/lib/routes";
import { ViewNav } from "@/ui/action";

export function SettingsHeading({
    tenant,
    members = false,
}: {
    tenant: number;
    members?: boolean;
}) {
    const t = useTranslations("Connections");
    const dashboard = useTranslations("Dashboard");
    const navigate = useNavigate();
    return (
        <>
            <div className="page-heading">
                <h1>{t("title")}</h1>
            </div>
            <ViewNav
                tabs
                label={t("title")}
                views={
                    [
                        ["settings", t("links")],
                        ["members", dashboard("members")],
                    ] as const
                }
                current={members ? "members" : "settings"}
                onSelect={(key) => navigate(routes[key](tenant))}
            />
        </>
    );
}
