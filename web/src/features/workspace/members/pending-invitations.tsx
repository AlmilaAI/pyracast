"use client";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import { api } from "@/lib/api/client";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { deviceZone, formatShortDate } from "@/lib/format/time";
import type { components } from "@/lib/schema";
import { AsyncButton } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { StatusTag } from "@/ui/vocabulary";

type Invitation = components["schemas"]["InvitationOutput"];

export function PendingInvitations({ tenantId }: { tenantId: number }) {
    const t = useTranslations("WorkspaceMembers");
    const locale = useLocale();
    const refresh = useRefresh();
    const [acting, setActing] = useState(false);
    const invitations = useApiQuery("/api/tenants/{tenant_id}/invitations/", {
        path: { tenant_id: tenantId },
    });
    const path = (invitation: Invitation) => ({
        path: { tenant_id: tenantId, invitation_id: invitation.id },
    });
    // One action of the list at a time: sending again and cancelling the same row both close it.
    async function act(send: () => Promise<unknown>) {
        setActing(true);
        try {
            await send();
        } finally {
            try {
                await refresh.workspace(tenantId);
            } finally {
                setActing(false);
            }
        }
    }
    if (
        invitations.data &&
        invitations.data.invitations.length === 0 &&
        !invitations.error
    )
        return null;
    return (
        <section className="panel narrow">
            <h2>{t("pending")}</h2>
            <Resource resource={invitations} loading={t("loading")}>
                {({ invitations: rows }) =>
                    rows.length > 0 ? (
                        <ul className="member-list">
                            {rows.map((invitation) => {
                                const undelivered =
                                    invitation.delivery_status === "failed" ||
                                    invitation.delivery_status === "uncertain";
                                return (
                                    <li
                                        key={invitation.id}
                                        className="workspace-member"
                                    >
                                        <span>
                                            <span>{invitation.email}</span>
                                            {invitation.state !== "pending" && (
                                                <StatusTag
                                                    group="InvitationState"
                                                    value={invitation.state}
                                                />
                                            )}
                                            {undelivered && (
                                                <StatusTag
                                                    group="NotificationDeliveryStatus"
                                                    value={
                                                        invitation.delivery_status
                                                    }
                                                />
                                            )}
                                            <small className="field-hint">
                                                {t(
                                                    invitation.state ===
                                                        "pending"
                                                        ? "expiresOn"
                                                        : "expiredOn",
                                                    {
                                                        date: formatShortDate(
                                                            locale,
                                                            invitation.expires_at,
                                                            deviceZone(),
                                                        ),
                                                    },
                                                )}
                                            </small>
                                            {invitation.delivery_status ===
                                                "uncertain" && (
                                                <small className="field-hint">
                                                    {t("deliveryUncertain")}
                                                </small>
                                            )}
                                            {invitation.delivery_status ===
                                                "failed" && (
                                                <small className="field-hint">
                                                    {t("deliveryFailed")}
                                                </small>
                                            )}
                                        </span>
                                        <div className="button-group">
                                            <AsyncButton
                                                variant="secondary"
                                                disabled={acting}
                                                label={t("resendNamed", {
                                                    email: invitation.email,
                                                })}
                                                errorTitle={t("resendFailed")}
                                                success={t("resent", {
                                                    email: invitation.email,
                                                })}
                                                onClick={() =>
                                                    act(() =>
                                                        api.post(
                                                            "/api/tenants/{tenant_id}/invitations/{invitation_id}/resend/",
                                                            path(invitation),
                                                        ),
                                                    )
                                                }
                                            >
                                                {t("resend")}
                                            </AsyncButton>
                                            <AsyncButton
                                                variant="secondary"
                                                disabled={acting}
                                                label={t("cancelNamed", {
                                                    email: invitation.email,
                                                })}
                                                errorTitle={t("cancelFailed")}
                                                success={t("cancelled")}
                                                onClick={() =>
                                                    act(() =>
                                                        api.delete(
                                                            "/api/tenants/{tenant_id}/invitations/{invitation_id}/",
                                                            path(invitation),
                                                        ),
                                                    )
                                                }
                                            >
                                                {t("cancel")}
                                            </AsyncButton>
                                        </div>
                                    </li>
                                );
                            })}
                        </ul>
                    ) : null
                }
            </Resource>
        </section>
    );
}
