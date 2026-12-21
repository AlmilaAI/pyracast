"use client";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import { useTrash } from "./bin";
import { api } from "@/lib/api/client";
import { deviceZone, formatRestoreDeadline } from "@/lib/format/time";
import { useNavigate } from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import { useRefresh } from "@/lib/api/query";
import { routes } from "@/lib/routes";
import { useErrorMessage } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { useForgetDeletion } from "./recent-deletion";

type DeletedRegion = components["schemas"]["TrashedRegionOutput"];
type Restore =
    | { kind: "idle" }
    | { kind: "restoring"; id: number }
    | { kind: "restored"; row: DeletedRegion }
    | { kind: "failed"; message: string };

export function RecycleBin({ tenant }: { tenant: number }) {
    const t = useTranslations("RecycleBin");
    const dashboard = useTranslations("Dashboard");
    const { regions, plantLabel: label } = useTrash(tenant);
    const manage = useCanManageWorkspace();
    usePageTitle(dashboard("recycleBin"));
    const locale = useLocale();
    const errorMessage = useErrorMessage();
    const navigate = useNavigate();
    const refresh = useRefresh();
    const forget = useForgetDeletion();
    const [restore, setRestore] = useState<Restore>({ kind: "idle" });
    // A restored row leaves the list before the reload that drops it arrives.
    const [restored, setRestored] = useState<number[]>([]);
    const rows =
        regions.data?.results.filter((row) => !restored.includes(row.id)) ?? [];
    function plantLabel(row: DeletedRegion) {
        return label(rows, row);
    }
    async function restoreRow(row: DeletedRegion) {
        setRestore({ kind: "restoring", id: row.id });
        try {
            await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/restore/",
                {
                    path: { tenant_id: tenant, region_id: row.id },
                },
            );
        } catch (failure) {
            setRestore({ kind: "failed", message: errorMessage(failure) });
            void refresh.workspace(tenant);
            return;
        }
        setRestored((current) => [...current, row.id]);
        forget(row.id);
        await refresh.workspace(tenant);
        setRestore({ kind: "restored", row });
    }
    return (
        <>
            <div className="page-heading">
                <div>
                    <h1>{dashboard("recycleBin")}</h1>
                </div>
            </div>
            {restore.kind === "failed" && (
                <Notice error focus>
                    {restore.message}
                </Notice>
            )}
            {restore.kind === "restored" && (
                <Notice focus>
                    <p>
                        {t("restored", {
                            plant: plantLabel(restore.row),
                        })}
                    </p>
                    <button
                        className="button secondary"
                        type="button"
                        onClick={() =>
                            navigate(routes.plant(tenant, restore.row.id))
                        }
                    >
                        {dashboard("openPlant")}
                    </button>
                </Notice>
            )}
            <section className="panel">
                <Resource
                    resource={regions}
                    loading={t("loadingDeletedPlants")}
                >
                    {() =>
                        rows.length ? (
                            <ul
                                className="trash-list"
                                aria-label={dashboard("recycleBin")}
                            >
                                {rows.map((row) => (
                                    <li className="trash-item" key={row.id}>
                                        <div>
                                            <h2>
                                                <bdi>{plantLabel(row)}</bdi>
                                            </h2>
                                            <p
                                                className="fine trash-meta"
                                                id={`bin-${row.id}`}
                                            >
                                                {t("restoreUntil", {
                                                    when: formatRestoreDeadline(
                                                        locale,
                                                        row.purge_after,
                                                        deviceZone(),
                                                    ),
                                                })}
                                            </p>
                                        </div>
                                        {manage && (
                                            <div>
                                                <button
                                                    className="button secondary"
                                                    aria-describedby={`bin-${row.id}`}
                                                    aria-label={
                                                        restore.kind ===
                                                            "restoring" &&
                                                        restore.id === row.id
                                                            ? undefined
                                                            : t("restore", {
                                                                  name: plantLabel(
                                                                      row,
                                                                  ),
                                                              })
                                                    }
                                                    disabled={
                                                        restore.kind ===
                                                            "restoring" ||
                                                        row.restore_blocker !==
                                                            null
                                                    }
                                                    onClick={() =>
                                                        void restoreRow(row)
                                                    }
                                                >
                                                    {restore.kind ===
                                                        "restoring" &&
                                                    restore.id === row.id
                                                        ? t("restoring")
                                                        : t("restoreAction")}
                                                </button>
                                                {row.restore_blocker && (
                                                    <p className="fine">
                                                        {t(
                                                            `blockers.${row.restore_blocker}`,
                                                        )}
                                                    </p>
                                                )}
                                            </div>
                                        )}
                                    </li>
                                ))}
                            </ul>
                        ) : (
                            <p>{t("noDeletedPlants")}</p>
                        )
                    }
                </Resource>
            </section>
        </>
    );
}
