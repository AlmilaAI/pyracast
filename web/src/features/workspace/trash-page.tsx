"use client";
import { useTranslations } from "next-intl";
import { RecycleBin } from "@/features/trash/recycle-bin";
import { useNavigate } from "@/lib/leave-guard";
import { routes } from "@/lib/routes";
import { AdminOnly } from "./admin-only";
import { useWorkspace } from "./workspace-shell";

export function TrashPage() {
    const t = useTranslations("Dashboard");
    const navigate = useNavigate();
    const { tenant } = useWorkspace();
    return (
        <AdminOnly>
            <button
                className="back-button"
                onClick={() => navigate(routes.portfolio(tenant.id))}
            >
                {t("overview")}
            </button>
            <RecycleBin key={tenant.id} tenant={tenant.id} />
        </AdminOnly>
    );
}
