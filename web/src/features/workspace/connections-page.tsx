"use client";
import { useTranslations } from "next-intl";
import { useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";
import { api } from "@/lib/api/client";
import { useRefresh } from "@/lib/api/query";
import { useNavigate } from "@/lib/leave-guard";
import { routes, routeId } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { usePageTitle } from "@/ui/page-title";
import { Notice } from "@/ui/ui";
import { AdminOnly } from "./admin-only";
import { SettingsHeading } from "./settings-heading";
import { useWorkspace } from "./workspace-shell";
import { Accounts, Details } from "./connections/account";
import type { Dashboard, Action } from "./connections/setup";
import "./connections/connections.css";

const url = "/api/tenants/{tenant_id}/links/";
type Read =
    | { kind: "loading" | "failed" }
    | { kind: "ready" | "writing"; data: Dashboard };

function Connections({
    tenant,
    selected,
}: {
    tenant: number;
    selected?: string;
}) {
    const t = useTranslations("Connections");
    const common = useTranslations("Bootstrap");
    const id = routeId(selected);
    const navigate = useNavigate();
    const refresh = useRefresh();
    const [state, setState] = useState<Read>({ kind: "loading" });
    const [version, setVersion] = useState(0);
    const writing = state.kind === "writing";
    useEffect(() => {
        if (writing) return;
        let active = true;
        let timer: number | undefined;
        async function read() {
            try {
                const data = await api.get(url, {
                    path: { tenant_id: tenant },
                    query: id ? { account: id } : undefined,
                });
                if (!active) return;
                setState({ kind: "ready", data });
                const row = data.accounts[0];
                if (id && row) {
                    const checking =
                        !row.failure &&
                        (row.phase === "checking" ||
                            row.phase === "reconnect" ||
                            row.plants.some((p) => p.link.state === "denied"));
                    timer = window.setTimeout(
                        () => void read(),
                        checking ? 2000 : row.code ? 10000 : 30000,
                    );
                }
            } catch {
                if (active) setState({ kind: "failed" });
            }
        }
        void read();
        return () => {
            active = false;
            window.clearTimeout(timer);
        };
    }, [tenant, id, version, writing]);
    const back = routes.settings(tenant);
    if (state.kind === "failed")
        return (
            <Notice error>
                {t("error")}{" "}
                <button
                    className="text-button"
                    onClick={() => setVersion((v) => v + 1)}
                >
                    {t("retry")}
                </button>{" "}
                <AppLink href={back}>{t("links")}</AppLink>
            </Notice>
        );
    if (!("data" in state)) return <p role="status">{common("loading")}</p>;
    const { data } = state;
    if (!selected)
        return (
            <>
                <SettingsHeading tenant={tenant} />
                <Accounts tenant={tenant} data={data} />
            </>
        );
    const account = id ? data.accounts[0] : undefined;
    function act(body: Action) {
        if (writing) return;
        setState({ kind: "writing", data });
        void api
            .post(url, {
                path: { tenant_id: tenant },
                body: { account: id, revision: account?.revision, ...body },
            })
            .then(
                (result) => {
                    if (
                        ["choose", "remove", "retry", "extend"].includes(
                            body.action,
                        )
                    )
                        void refresh.workspace(tenant);
                    if (body.action === "start" || body.action === "remove")
                        navigate(
                            routes.settings(
                                tenant,
                                body.action === "start" ? result.id : undefined,
                            ),
                            "replace",
                        );
                    else setState({ kind: "loading" });
                },
                () => setState({ kind: "failed" }),
            );
    }
    return (
        <>
            <AppLink href={back}>← {t("links")}</AppLink>
            <fieldset
                className="link-task"
                disabled={writing}
                aria-busy={writing}
            >
                {account ? (
                    <Details
                        key={account.revision}
                        tenant={tenant}
                        account={account}
                        data={data}
                        act={act}
                    />
                ) : (
                    <section className="panel narrow">
                        <h1>{t("which")}</h1>
                        <button
                            className="button"
                            onClick={() => act({ action: "start" })}
                        >
                            Huawei FusionSolar
                        </button>
                        <p>{t("access")}</p>
                    </section>
                )}
            </fieldset>
        </>
    );
}

export function ConnectionsPage() {
    const { tenant, tenantLabel } = useWorkspace();
    const t = useTranslations("Connections");
    usePageTitle(`${t("links")} · ${tenantLabel}`);
    const selected = useSearchParams().get("account") ?? undefined;
    return (
        <AdminOnly>
            {tenant.plant_links && (
                <Connections
                    key={`${tenant.id}-${selected}`}
                    tenant={tenant.id}
                    selected={selected}
                />
            )}
        </AdminOnly>
    );
}
