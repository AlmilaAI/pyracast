import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { api } from "@/lib/api/client";
import { formatDay, plantDay } from "@/lib/format/time";
import { ConfirmAction } from "@/ui/action";
import { Notice } from "@/ui/ui";
import { Copy, field } from "./guide";
import type { Account } from "./setup";

type State =
    | { kind: "idle" | "opening" | "failed" }
    | {
          kind: "open" | "sending" | "refused";
          url: string;
          expires: string;
      };

export function Share({
    account,
    tenant,
    site,
    refresh,
}: {
    account: Account;
    tenant: number;
    site?: number;
    refresh: () => void;
}) {
    const t = useTranslations("Connections");
    const locale = useLocale();
    const [state, setState] = useState<State>({ kind: "idle" });
    const replacing =
        !!site && !!account.installer_until && site !== account.installer_site;
    const waiting = replacing ? undefined : account.installer_until;
    const name = account.plants.find((p) => p.site === site)?.name;
    const delivery = account.installer_delivery;
    const [confirm, setConfirm] = useState(false);
    const busy = state.kind === "opening" || state.kind === "sending";
    async function submit(withdraw: boolean, email?: string) {
        if (busy) return;
        setConfirm(false);
        setState(
            "url" in state && email
                ? { ...state, kind: "sending" }
                : { kind: "opening" },
        );
        try {
            const result = await api.post(
                "/api/tenants/{tenant_id}/links/installer/",
                {
                    path: { tenant_id: tenant },
                    body: {
                        account: account.id,
                        revision: account.revision,
                        withdraw,
                        email,
                        site: waiting
                            ? (account.installer_site ?? undefined)
                            : site,
                    },
                },
            );
            if (result.url && result.expires)
                setState({
                    kind: "open",
                    url: result.url,
                    expires: result.expires,
                });
            else setState({ kind: "idle" });
            refresh();
        } catch {
            setState(
                "url" in state && email
                    ? { ...state, kind: "refused" }
                    : { kind: "failed" },
            );
            refresh();
        }
    }
    if (waiting && confirm)
        return (
            <ConfirmAction
                label={t("withdraw")}
                cancel={t("cancel")}
                confirm={t("withdraw")}
                confirming={t("withdraw")}
                pending={busy}
                onCancel={() => setConfirm(false)}
                onConfirm={() => void submit(true)}
            >
                {t("confirmWithdraw")}
            </ConfirmAction>
        );
    const expires = waiting;
    return (
        <section className="panel">
            {name && <strong>{name}</strong>}
            {waiting && <h2>{t("invited")}</h2>}
            {expires ? (
                <p>
                    {t("valid", {
                        date: formatDay(
                            locale,
                            plantDay("Europe/Istanbul", 0, new Date(expires)),
                        ),
                    })}
                </p>
            ) : (
                <p>{t(replacing ? "replacing" : "private")}</p>
            )}
            {state.kind === "failed" && <Notice error>{t("error")}</Notice>}
            {"url" in state && state.expires === waiting ? (
                <>
                    <Copy label={t("share")} value={state.url} />
                    <form
                        onSubmit={(e) => {
                            e.preventDefault();
                            void submit(
                                false,
                                field(new FormData(e.currentTarget), "email"),
                            );
                        }}
                    >
                        <label>
                            {t("address")}
                            <input
                                type="email"
                                required
                                name="email"
                                autoComplete="off"
                            />
                        </label>
                        <button
                            type="submit"
                            className="button"
                            disabled={busy || !waiting}
                        >
                            {t("send")}
                        </button>

                        {state.kind === "refused" && (
                            <Notice error>{t("later")}</Notice>
                        )}
                    </form>
                </>
            ) : (
                <button
                    className="button"
                    disabled={busy}
                    onClick={() => void submit(false)}
                >
                    {t(waiting ? "resend" : "installer")}
                </button>
            )}
            {waiting && delivery && (
                <Notice>
                    {t(
                        delivery === "sent"
                            ? "delivered"
                            : delivery === "uncertain"
                              ? "uncertain"
                              : ["failed", "skipped"].includes(delivery)
                                ? "mailFailed"
                                : "sent",
                    )}
                </Notice>
            )}
            {waiting && (
                <div className="link-actions">
                    {!account.plants.length && <p>{t("handoff")}</p>}
                    <button
                        className="text-button"
                        disabled={busy}
                        onClick={() => setConfirm(true)}
                    >
                        {t("withdraw")}
                    </button>
                </div>
            )}
        </section>
    );
}
