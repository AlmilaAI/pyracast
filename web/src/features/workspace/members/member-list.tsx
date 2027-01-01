"use client";
import { useTranslations } from "next-intl";
import { useRef } from "react";
import { useApiQuery } from "@/lib/api/query";
import { Resource } from "@/ui/resource";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import {
    RemovalOutcome,
    RemovalQuestion,
    useMemberRemoval,
} from "./member-removal";

export function MemberList({
    tenantId,
    userId,
}: {
    tenantId: number;
    userId: number;
}) {
    const t = useTranslations("WorkspaceMembers");
    const canManage = useCanManageWorkspace();
    const label = useLabel();
    const heading = useRef<HTMLHeadingElement>(null);
    const removal = useMemberRemoval(tenantId, heading);
    const members = useApiQuery("/api/tenants/{tenant_id}/members/", {
        path: { tenant_id: tenantId },
    });
    return (
        <section className="panel narrow">
            <h2 ref={heading} tabIndex={-1}>
                {t("members")}
            </h2>
            <RemovalOutcome removal={removal} />
            <Resource resource={members} loading={t("loading")}>
                {(data) => (
                    <ul className="member-list">
                        {data.members.map((member) => (
                            <li key={member.id} className="workspace-member">
                                <span>
                                    <span>{member.email}</span>
                                    <small className="field-hint">
                                        {label("WorkspaceRole", member.role)}
                                    </small>
                                </span>
                                {canManage &&
                                    member.role === "viewer" &&
                                    member.id !== userId && (
                                        <button
                                            type="button"
                                            className="text-button member-remove"
                                            disabled={
                                                removal.removal.status ===
                                                "pending"
                                            }
                                            aria-label={t("removeNamed", {
                                                email: member.email,
                                            })}
                                            onClick={() => removal.ask(member)}
                                        >
                                            {t("remove")}
                                        </button>
                                    )}
                            </li>
                        ))}
                    </ul>
                )}
            </Resource>
            <RemovalQuestion removal={removal} />
        </section>
    );
}
