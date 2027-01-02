import { useLocale, useTranslations } from "next-intl";
import { useState, useRef, useEffect } from "react";
import { useFormat } from "@/lib/format/use-format";
import { formatShortTime, plantDay } from "@/lib/format/time";
import type { components } from "@/lib/schema";
import { Notice } from "@/ui/ui";

export type Account = components["schemas"]["LinkAccountOutput"];
export type Action = components["schemas"]["LinkAction"];
export type Dashboard = components["schemas"]["ConnectionsOutput"];
export type Task = { account: Account; act: (body: Action) => void };

export function field(data: FormData, name: string) {
    const value = data.get(name);
    return typeof value === "string" && value ? value : undefined;
}

function Copy({ label, value }: { label: string; value: string }) {
    const t = useTranslations("Connections");
    const [result, setResult] = useState<"copy" | "copied" | "manual">("copy");
    return (
        <div className="link-copy">
            <div>
                <span className="fine">{label}</span>
                <code>{value}</code>
            </div>
            <button
                className="button secondary"
                type="button"
                onClick={() => {
                    if (!navigator.clipboard) {
                        setResult("manual");
                        return;
                    }
                    void navigator.clipboard.writeText(value).then(
                        () => setResult("copied"),
                        () => setResult("manual"),
                    );
                }}
            >
                {t(result)}
            </button>
        </div>
    );
}

function Credentials({ account }: { account: Account }) {
    const t = useTranslations("Connections");
    return (
        <>
            {account.username && (
                <Copy label={t("username")} value={account.username} />
            )}
            {account.code && <Copy label={t("code")} value={account.code} />}
        </>
    );
}

function Host({
    account,
    hosts,
    onHost,
}: {
    account: Account;
    hosts: string[];
    onHost?: (value: string) => void;
}) {
    const t = useTranslations("Connections");
    return (
        <label>
            {t("host")}
            <select
                name="host"
                onChange={(e) => onHost?.(e.target.value)}
                defaultValue={account.host}
            >
                {hosts.map((host) => (
                    <option key={host}>{host}</option>
                ))}
            </select>
            <span className="fine">{t("hostHint")}</span>
        </label>
    );
}

export function Guide({ account, act, hosts }: Task & { hosts: string[] }) {
    const t = useTranslations("Connections");
    const { step } = account;
    const heading = useRef<HTMLHeadingElement>(null);
    useEffect(() => {
        heading.current?.focus();
    }, [step]);
    const stages = [
        {
            title: t("menu"),
            help: t("portal"),
            fields: <Host account={account} hosts={hosts} />,
            aside: (
                <>
                    {(["current", "older"] as const).map((key) => (
                        <ol key={key}>
                            {t(key)
                                .split(" → ")
                                .map((word, i) => (
                                    <li key={i}>{word}</li>
                                ))}
                        </ol>
                    ))}
                </>
            ),
        },
        {
            title: t("paste"),
            help: t("password"),
            fields: <Credentials account={account} />,
        },
        {
            title: t("scope"),
            help: t("scopeHelp"),
            fields: (
                <label>
                    {t("optional")}
                    <input
                        type="date"
                        name="deadline"
                        defaultValue={account.deadline ?? ""}
                        min={plantDay("Europe/Istanbul", 1)}
                    />
                </label>
            ),
            aside: (
                <>
                    <strong>{t("associated")}</strong>
                    <strong>{t("portalDeadline")}</strong>
                    <strong>✓ {t("basic")}</strong>
                </>
            ),
        },
        {
            title: t("finish"),
            help: t("finishHelp"),
            fields: null,
            aside: (
                <>
                    <strong>{t("portalPlants")}</strong>
                    <p>☑ → » → ☑</p>
                    <strong>{t("portalOk")}</strong>
                </>
            ),
        },
    ][step - 1];
    if (!stages) return null;
    return (
        <form
            className="panel"
            onSubmit={(e) => {
                e.preventDefault();
                const data = new FormData(e.currentTarget);
                const host = field(data, "host");
                const deadline = field(data, "deadline");
                act(
                    step === 4
                        ? { action: "check" }
                        : {
                              action: "guide",
                              step: step + 1,
                              host,
                              deadline,
                          },
                );
            }}
        >
            <div className="link-guide">
                <div>
                    <span className="fine">{t("step", { step })}</span>
                    <progress
                        aria-label={t("step", { step })}
                        max="4"
                        value={step}
                    />
                    <h2 tabIndex={-1} ref={heading}>
                        {stages.title}
                    </h2>
                    <p>{stages.help}</p>
                    {stages.fields}
                </div>
                {stages.aside && (
                    <div className="link-example" aria-hidden={step !== 1}>
                        {stages.aside}
                    </div>
                )}
            </div>
            <div className="link-actions">
                {step > 1 && (
                    <button
                        type="button"
                        className="button secondary"
                        onClick={() => act({ action: "guide", step: step - 1 })}
                    >
                        {t("previous")}
                    </button>
                )}
                <button type="submit" className="button">
                    {t(step === 4 ? "done" : "next")}
                </button>
            </div>
        </form>
    );
}

const advice: Record<
    string,
    | "blocked"
    | "expired"
    | "permission"
    | "refused"
    | "unknown"
    | "owner"
    | "busy"
    | "quota"
    | undefined
    | "listingFailed"
> = {
    listing_failed: "listingFailed",
    login_uncertain: "busy",
    login_refused: "refused",
    unknown_account: "unknown",
    blocked: "blocked",
    expired_account: "expired",
    owner_disabled: "owner",
    permission: "permission",
    busy: "busy",
    throttle: "busy",
    unavailable: "busy",
    daily_cap: "quota",
};

export function remedy(account: Account) {
    if (
        !account.owned &&
        !(
            account.failure === "owner_disabled" &&
            account.plants.some((p) => p.link.state === "denied")
        )
    )
        return "shared";
    if (
        account.failure === "unavailable" &&
        account.code &&
        account.phase === "checking"
    )
        return "wrongHost";
    return advice[account.failure] ?? "checkFailed";
}
export function canRetry(account: Account) {
    return (
        !!account.failure &&
        !["quota", "busy", "shared", "listingFailed", "wrongHost"].includes(
            remedy(account),
        )
    );
}

export function Repair({ account, act, hosts }: Task & { hosts: string[] }) {
    const t = useTranslations("Connections");
    const locale = useLocale();
    const message = remedy(account);
    const credentials = message === "refused" || message === "unknown";
    const replace = credentials && !account.code;
    const [address, setAddress] = useState(account.host);
    const changeHost = message === "wrongHost";
    return (
        <form
            className="panel"
            onSubmit={(e) => {
                e.preventDefault();
                const data = new FormData(e.currentTarget);
                act(
                    replace
                        ? { action: "replace" }
                        : {
                              action: "retry",
                              host: field(data, "host"),
                              deadline: field(data, "deadline"),
                          },
                );
            }}
        >
            <Notice warning>
                {t(message)}{" "}
                {account.next_attempt &&
                    t(
                        account.failure === "listing_failed" &&
                            account.phase === "active"
                            ? "retryFrom"
                            : "nextAttempt",
                        {
                            time: formatShortTime(
                                locale,
                                account.next_attempt,
                                "Europe/Istanbul",
                            ),
                        },
                    )}
            </Notice>
            {credentials && <Credentials account={account} />}
            {(changeHost ||
                (credentials &&
                    account.code &&
                    account.phase === "checking")) && (
                <Host account={account} hosts={hosts} onHost={setAddress} />
            )}
            {message === "expired" && account.owned && (
                <label>
                    {t("optional")}
                    <input
                        name="deadline"
                        type="date"
                        min={plantDay("Europe/Istanbul", 1)}
                    />
                </label>
            )}
            {(canRetry(account) || changeHost) && (
                <button
                    type="submit"
                    disabled={changeHost && address === account.host}
                    className="button"
                >
                    {t(
                        changeHost
                            ? "changeAddress"
                            : replace
                              ? "replace"
                              : !account.plants.length
                                ? "retry"
                                : "reconnect",
                    )}
                </button>
            )}
        </form>
    );
}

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
}: Pick<Dashboard, "plants"> & {
    sites: Station[];
    choice: (site: Station) => number;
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
                            onChange(site.code, Number(e.target.value))
                        }
                    >
                        <option value={0}>{t("skip")}</option>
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
}: Task & Pick<Dashboard, "plants">) {
    const t = useTranslations("Connections");
    const eligible = new Set(
        plants.filter((p) => !p.restricted).map((p) => p.id),
    );
    const matches = initialMatches(account, eligible);
    const [edits, setEdits] = useState(new Map<string, number>());
    const [expanded, setExpanded] = useState(false);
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
            onChange={(code, id) => setEdits(new Map(edits).set(code, id))}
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
            {!account.stations.length && <p>{t("none")}</p>}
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
