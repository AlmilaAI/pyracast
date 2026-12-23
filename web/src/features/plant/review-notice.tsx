"use client";
import { useTranslations } from "next-intl";
import type { RegionScope, Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { useRefresh } from "@/lib/api/query";
import { useNavigate } from "@/lib/leave-guard";
import { contactEmail } from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { AsyncButton } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";

export function ReviewNotice({
    region,
    scope,
    correcting = false,
}: {
    region: Site;
    scope: RegionScope;
    correcting?: boolean;
}) {
    const t = useTranslations("PlantWorkspace");
    const refresh = useRefresh();
    const navigate = useNavigate();
    const canManage = useCanManageWorkspace();
    if (region.status === "approved" || region.status === "pending")
        return null;
    const rejected = region.status === "rejected";
    const reason = region.review_reason;
    return (
        <Notice warning>
            <p>
                {rejected
                    ? canManage
                        ? reason
                            ? t("rejectedResubmitWithReason", { reason })
                            : t("rejectedResubmit")
                        : reason
                          ? t("rejectedWithReason", { reason })
                          : t("rejectedNotice")
                    : t("approvalStatus", { contact: contactEmail })}
            </p>
            {!rejected && reason && <p>{reason}</p>}
            {rejected && canManage && (
                <div className="button-group">
                    {!correcting && (
                        <button
                            type="button"
                            className="button"
                            onClick={() =>
                                navigate(
                                    routes.plant(
                                        scope.tenant_id,
                                        scope.region_id,
                                        "settings",
                                        { view: "configuration" },
                                    ),
                                )
                            }
                        >
                            {t("correctDetails")}
                        </button>
                    )}
                    <AsyncButton
                        variant="secondary"
                        success={t("resubmitted")}
                        onClick={async () => {
                            await api.post(
                                "/api/tenants/{tenant_id}/regions/{region_id}/resubmit/",
                                {
                                    path: {
                                        tenant_id: scope.tenant_id,
                                        region_id: scope.region_id,
                                    },
                                    body: {
                                        expected_revision: region.revision,
                                    },
                                },
                            );
                            await refresh.workspace(scope.tenant_id);
                        }}
                    >
                        {t("resubmit")}
                    </AsyncButton>
                </div>
            )}
        </Notice>
    );
}
