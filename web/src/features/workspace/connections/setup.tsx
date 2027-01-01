import { useTranslations } from "next-intl";
import { useState } from "react";
import { plantDay } from "@/lib/format/time";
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
            <Copy label={t("username")} value={account.username} />
            {account.code && <Copy label={t("code")} value={account.code} />}
        </>
    );
}

function Host({ account, hosts }: { account: Account; hosts: string[] }) {
    const t = useTranslations("Connections");
    return (
        <label>
            {t("host")}
            <select name="host" defaultValue={account.host}>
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
            aside: (
                <>
                    <strong>{t("username")}</strong>
                    <code>{account.username}</code>
                    <strong>{t("code")}</strong>
                    <code>••••••••••••</code>
                </>
            ),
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
                    <strong>Associated user</strong>
                    <strong>Deadline</strong>
                    <strong>✓ Basic APIs</strong>
                </>
            ),
        },
        {
            title: t("finish"),
            help: t("finishHelp"),
            fields: null,
            aside: (
                <>
                    <strong>Plant list</strong>
                    <p>☑ → » → ☑</p>
                    <strong>OK</strong>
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
                    <progress max="4" value={step} />
                    <h2>{stages.title}</h2>
                    <p>{stages.help}</p>
                    {stages.fields}
                </div>
                <div className="link-example" aria-hidden={step !== 1}>
                    {stages.aside}
                </div>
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
                <button className="button">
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
> = {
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

export function Repair({ account, act, hosts }: Task & { hosts: string[] }) {
    const t = useTranslations("Connections");
    const message = advice[account.failure || "owner_disabled"] ?? "uncertain";
    const credentials = message === "refused" || message === "unknown";
    const replace = credentials && !account.code && account.owned;
    const retry = !["uncertain", "quota", "busy"].includes(message);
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
            <Notice warning>{t(message)}</Notice>
            {credentials && <Credentials account={account} />}
            {credentials && account.code && account.phase === "checking" && (
                <Host account={account} hosts={hosts} />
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
            {retry && (
                <button className="button">
                    {t(replace ? "replace" : "reconnect")}
                </button>
            )}
        </form>
    );
}

export function Choose({
    account,
    act,
    plants,
}: Task & Pick<Dashboard, "plants">) {
    const t = useTranslations("Connections");
    const [choices, setChoices] = useState<Record<string, number>>(() =>
        Object.fromEntries(
            account.stations.map((s) => [
                s.code,
                account.plants.find((p) => p.code === s.code)?.plant ??
                    s.proposal ??
                    0,
            ]),
        ),
    );
    const selected = Object.entries(choices).filter(([, id]) => id);
    return (
        <section className="panel">
            <h2>{t("choose")}</h2>
            {!account.stations.length ? (
                <>
                    <p>{t("none")}</p>
                    <button
                        className="button"
                        onClick={() => act({ action: "check" })}
                    >
                        {t("refresh")}
                    </button>
                </>
            ) : (
                <>
                    <p>{t("verify")}</p>
                    {plants.some((p) => p.restricted) && (
                        <Notice>{t("restricted")}</Notice>
                    )}
                    {account.stations.map((site) => (
                        <label className="link-pair" key={site.code}>
                            <span>
                                {site.name}
                                {site.capacity_kwp !== null && (
                                    <span className="fine">
                                        {" "}
                                        · {site.capacity_kwp} kWp
                                    </span>
                                )}
                            </span>
                            <select
                                value={choices[site.code]}
                                onChange={(e) =>
                                    setChoices({
                                        ...choices,
                                        [site.code]: Number(e.target.value),
                                    })
                                }
                            >
                                <option value={0}>{t("skip")}</option>
                                {plants.map((p) => (
                                    <option
                                        key={p.id}
                                        value={p.id}
                                        disabled={p.restricted}
                                    >
                                        {p.name} · {p.capacity_kwp} kWp
                                    </option>
                                ))}
                            </select>
                        </label>
                    ))}
                    <div className="link-actions">
                        <button
                            className="button"
                            disabled={!selected.length}
                            onClick={() =>
                                act({
                                    action: "choose",
                                    choices: selected.map(([code, plant]) => ({
                                        code,
                                        plant,
                                    })),
                                })
                            }
                        >
                            {t("confirm", { count: selected.length })}
                        </button>
                    </div>
                </>
            )}
        </section>
    );
}
