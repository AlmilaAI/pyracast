import { useTranslations } from "next-intl";
import { routes } from "@/lib/routes";
import { useNavigate } from "@/lib/leave-guard";
import { useStationMatches } from "../workspace-shell";
import { useState } from "react";
import { useFormat } from "@/lib/format/use-format";

import type { components } from "@/lib/schema";
import { Notice } from "@/ui/ui";

export type Account = components["schemas"]["LinkAccountOutput"];
export type Action = components["schemas"]["LinkAction"];
export type Dashboard = components["schemas"]["ConnectionsOutput"];
export type Task = { account: Account; act: (body: Action) => void };

type Station = Account["stations"][number];

function initialMatches(account: Account, eligible: Set<number>) {
    const existing = new Map(account.plants.map((p) => [p.code, p.plant]));
    const proposed = Map.groupBy(
        account.stations,
        (s) => existing.get(s.code) ?? s.proposal,
    );
    const matches = new Map<string, number>();
    for (const [id, sites] of proposed) {
        if (id === null || !eligible.has(id)) continue;
        for (const site of sites) {
            if (sites.length === 1 || existing.has(site.code))
                matches.set(site.code, id);
        }
    }
    return matches;
}

function PlantPairs({
    sites,
    plants,
    choice,
    onChange,
    onAdd,
}: Pick<Dashboard, "plants"> & {
    sites: Station[];
    choice: (site: Station) => number;
    onAdd: (station: Station) => void;
    onChange: (code: string, id: number) => void;
}) {
    const format = useFormat();
    const t = useTranslations("Connections");
    const options = plants.map((p) => (
        <option key={p.id} value={p.id} disabled={p.restricted}>
            {p.name} · {format.plantSize(p.capacity_kwp / 1000)}
        </option>
    ));
    return (
        <>
            <div className="link-columns" aria-hidden="true">
                <span>FusionSolar</span>
                <span>Pyracast</span>
            </div>
            {sites.map((site) => (
                <label className="link-pair" key={site.code}>
                    <span>
                        <span className="link-source">FusionSolar</span>
                        {site.name}
                        {site.capacity_kwp !== null && (
                            <span className="fine">
                                {" "}
                                · {format.plantSize(site.capacity_kwp / 1000)}
                            </span>
                        )}
                    </span>
                    <span className="link-source">Pyracast</span>
                    <select
                        value={choice(site)}
                        aria-label={`FusionSolar ${site.name} → Pyracast`}
                        onChange={(e) =>
                            e.target.value === "-1"
                                ? onAdd(site)
                                : onChange(site.code, Number(e.target.value))
                        }
                    >
                        <option value={0}>{t("skip")}</option>
                        <option value={-1}>{t("add")}</option>
                        {options}
                    </select>
                </label>
            ))}
        </>
    );
}

export function Choose({
    account,
    act,
    plants,
    tenant,
}: Task & Pick<Dashboard, "plants"> & { tenant: number }) {
    const t = useTranslations("Connections");
    const eligible = new Set(
        plants.filter((p) => !p.restricted).map((p) => p.id),
    );
    const matches = initialMatches(account, eligible);
    const { matches: previous, saveMatches } = useStationMatches();
    const edits =
        previous?.tenant === tenant &&
        previous.account === account.id &&
        previous.revision === account.revision
            ? previous.choices
            : new Map<string, number>();
    const [expanded, setExpanded] = useState(edits.size > 0);
    const navigate = useNavigate();
    if (account.phase !== "choose") return null;
    const choice = (s: Station) => {
        const id = edits.get(s.code) ?? matches.get(s.code) ?? 0;
        return eligible.has(id) ? id : 0;
    };
    const selected = account.stations.flatMap((s) => {
        const plant = choice(s);
        return plant ? [{ code: s.code, plant }] : [];
    });
    const manual = account.stations.filter((s) => !matches.has(s.code));
    const matched = account.stations.filter((s) => matches.has(s.code));
    const skipped = matched.filter((s) => !choice(s)).length;
    const pairs = (sites: Station[]) => (
        <PlantPairs
            sites={sites}
            plants={plants}
            choice={choice}
            onAdd={(s) =>
                navigate(
                    `${routes.portfolio(tenant)}?connection=${account.id}&revision=${account.revision}&station=${account.stations.indexOf(s) + 1}`,
                )
            }
            onChange={(code, id) =>
                saveMatches({
                    tenant,
                    account: account.id,
                    revision: account.revision,
                    choices: new Map(edits).set(code, id),
                })
            }
        />
    );
    return (
        <section className="panel">
            {account.plants
                .filter((p) => p.missing)
                .map((p) => (
                    <Notice key={p.code} warning>
                        {p.name} · {t("missing")}
                    </Notice>
                ))}
            {!account.stations.length && (
                <p>{t(account.list_expired ? "listExpired" : "none")}</p>
            )}
            {manual.length > 0 && (
                <>
                    <h2>{t("manualMatch", { count: manual.length })}</h2>
                    {plants.some((p) => p.restricted) && (
                        <Notice>{t("restricted")}</Notice>
                    )}
                    {pairs(manual)}
                </>
            )}
            {matched.length > 0 && (
                <details
                    open={expanded}
                    className="link-matches"
                    onToggle={(e) => setExpanded(e.currentTarget.open)}
                >
                    <summary>
                        {t("matched", { count: matched.length - skipped })}
                        {skipped > 0 &&
                            " · " + t("skipped", { count: skipped })}
                    </summary>
                    {expanded && pairs(matched)}
                </details>
            )}
            <div className="link-actions link-confirm">
                {account.plants.length > 0 && (
                    <button
                        className="button secondary"
                        onClick={() => act({ action: "cancel" })}
                    >
                        {t("cancel")}
                    </button>
                )}
                {account.stations.length ? (
                    <button
                        className="button"
                        disabled={!selected.length}
                        onClick={() =>
                            act({ action: "choose", choices: selected })
                        }
                    >
                        {t("confirm", { count: selected.length })}
                    </button>
                ) : (
                    <button
                        className="button"
                        onClick={() => act({ action: "check" })}
                    >
                        {t("refresh")}
                    </button>
                )}
            </div>
        </section>
    );
}
