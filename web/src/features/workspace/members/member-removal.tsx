"use client";
import { useTranslations } from "next-intl";
import { useRef, useState, type RefObject } from "react";
import { api } from "@/lib/api/client";
import { useRefresh } from "@/lib/api/query";
import { ConfirmAction } from "@/ui/action";
import { useErrorMessage } from "@/ui/form";
import { Notice } from "@/ui/ui";

type Person = { id: number; email: string };

type Removal =
    | { status: "idle" }
    | { status: "confirming" | "pending"; person: Person }
    | { status: "success"; email: string }
    | { status: "error"; message: string };

// The one way a member leaves from this page: asked, confirmed, and then told at `place`.
export function useMemberRemoval(
    tenantId: number,
    place: RefObject<HTMLElement | null>,
) {
    const [removal, setRemoval] = useState<Removal>({ status: "idle" });
    const removing = useRef(false);
    const refresh = useRefresh();
    const errorMessage = useErrorMessage();
    async function remove(person: Person) {
        if (removing.current) return;
        removing.current = true;
        setRemoval({ status: "pending", person });
        try {
            await api.delete("/api/tenants/{tenant_id}/members/{user_id}/", {
                path: { tenant_id: tenantId, user_id: person.id },
            });
            setRemoval({ status: "success", email: person.email });
        } catch (failure) {
            setRemoval({
                status: "error",
                message: errorMessage(failure),
            });
        } finally {
            removing.current = false;
            await refresh.workspace(tenantId);
            place.current?.focus();
        }
    }
    return {
        removal,
        ask: (person: Person) => setRemoval({ status: "confirming", person }),
        cancel: () => {
            setRemoval({ status: "idle" });
            place.current?.focus();
        },
        remove,
    };
}

type MemberRemoval = ReturnType<typeof useMemberRemoval>;

export function RemovalOutcome({
    removal: { removal },
}: {
    removal: MemberRemoval;
}) {
    const t = useTranslations("WorkspaceMembers");
    if (removal.status === "success")
        return <Notice>{t("removed", { email: removal.email })}</Notice>;
    if (removal.status === "error")
        return <Notice error>{removal.message}</Notice>;
    return null;
}

export function RemovalQuestion({
    removal: { removal, cancel, remove },
}: {
    removal: MemberRemoval;
}) {
    const t = useTranslations("WorkspaceMembers");
    if (removal.status !== "confirming" && removal.status !== "pending")
        return null;
    return (
        <ConfirmAction
            key={removal.person.id}
            label={t("confirmRemoval")}
            cancel={t("keepMember")}
            confirm={t("remove")}
            confirming={t("removing")}
            pending={removal.status === "pending"}
            onCancel={cancel}
            onConfirm={() => void remove(removal.person)}
        >
            <p className="member-removal-question">{t("removeQuestion")}</p>
            <p>{removal.person.email}</p>
            <p>{t("removeHelp")}</p>
        </ConfirmAction>
    );
}
