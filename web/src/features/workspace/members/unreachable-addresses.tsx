"use client";
import { useTranslations } from "next-intl";
import { useRef } from "react";
import { api } from "@/lib/api/client";
import { useRefresh } from "@/lib/api/query";
import { deviceZone, plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import { AsyncButton } from "@/ui/form";
import { ReadFailed } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import {
    useUnreachable,
    useUnreachableTitle,
    type UnreachableCard,
} from "../unreachable";
import {
    RemovalOutcome,
    RemovalQuestion,
    useMemberRemoval,
} from "./member-removal";

function Facts({ card }: { card: UnreachableCard }) {
    const t = useTranslations("UnreachableAddresses");
    const format = useFormat();
    const day = format.shortDay(
        card.returned_on,
        plantDay(deviceZone()),
        "long",
    );
    const silent = card.only_reader_of.join(", ");
    if (card.kind === "domain") return <p>{t("askDomain")}</p>;
    const refused = card.state === "refused";
    const sentences = [
        t(refused ? "refused" : "gone", { day }),
        card.changed_to && t("changed", { address: card.changed_to }),
        silent
            ? t("nobody", { plants: silent })
            : card.mailed && card.state === "paused" && t("paused"),
    ];
    return (
        <>
            <p>{sentences.filter(Boolean).join(" ")}</p>
            <p>
                {t(card.kind === "member" ? "askMember" : "askTyped")}
                {refused && ` ${t("allow", { contact: contactEmail })}`}
            </p>
        </>
    );
}

function Card({
    card,
    tenantId,
    remove,
}: {
    card: UnreachableCard;
    tenantId: number;
    remove: (person: { id: number; email: string }) => void;
}) {
    const t = useTranslations("UnreachableAddresses");
    const members = useTranslations("WorkspaceMembers");
    const common = useTranslations("Common");
    const title = useUnreachableTitle();
    const refresh = useRefresh();
    const canManage = useCanManageWorkspace();
    const address = card.changed_to || card.address;
    const decide = (decision: "works" | "unlist") => async () => {
        await api.post(
            "/api/tenants/{tenant_id}/unreachable-addresses/{entry_id}/",
            {
                path: { tenant_id: tenantId, entry_id: card.id },
                body: { decision },
            },
        );
        await refresh.workspace(tenantId);
    };
    const { user_id: userId } = card;
    const works = {
        member: t("works"),
        typed: t("retry"),
        domain: t("solved"),
    }[card.kind];
    return (
        <section
            className="panel narrow"
            aria-labelledby={`unreachable-${card.id}`}
        >
            <h2 id={`unreachable-${card.id}`} className="unreachable-title">
                {title(card)}
            </h2>
            <Facts card={card} />
            <div className="button-group">
                {canManage && userId !== null && (
                    <button
                        type="button"
                        className="button secondary"
                        onClick={() => remove({ id: userId, email: address })}
                    >
                        {members("remove")}
                    </button>
                )}
                {card.kind === "typed" && (
                    <AsyncButton
                        variant="secondary"
                        onClick={decide("unlist")}
                        success={t("unlisted", { address })}
                    >
                        {t("unlist")}
                    </AsyncButton>
                )}
                <AsyncButton
                    variant="secondary"
                    onClick={decide("works")}
                    success={
                        card.mailed
                            ? t("sending", { address })
                            : common("saved")
                    }
                >
                    {works}
                </AsyncButton>
            </div>
            {card.kind === "member" && card.mailed && (
                <div className="unreachable-unlist">
                    <AsyncButton
                        variant="quiet"
                        onClick={decide("unlist")}
                        success={t("unlisted", { address })}
                    >
                        {t("unlistMember")}
                    </AsyncButton>
                    <span className="field-hint">{t("accessStays")}</span>
                </div>
            )}
        </section>
    );
}

export function UnreachableAddresses({ tenantId }: { tenantId: number }) {
    const place = useRef<HTMLDivElement>(null);
    const removal = useMemberRemoval(tenantId, place);
    const unreachable = useUnreachable(tenantId);
    return (
        <div ref={place} tabIndex={-1}>
            <RemovalOutcome removal={removal} />
            <RemovalQuestion removal={removal} />
            {unreachable.error && !unreachable.data && (
                <ReadFailed resource={unreachable} />
            )}
            {unreachable.data?.addresses.map((card) => (
                <Card
                    key={card.id}
                    card={card}
                    tenantId={tenantId}
                    remove={removal.ask}
                />
            ))}
        </div>
    );
}
