import { useLocale, useTranslations } from "next-intl";
import { useState, useRef, useEffect } from "react";
import { formatShortTime, plantDay } from "@/lib/format/time";
import { Notice } from "@/ui/ui";
import type { Account, Action } from "./setup";
import { fusionSolar } from "./fusionsolar";

export function field(data: FormData, name: string) {
    const value = data.get(name);
    return typeof value === "string" && value ? value : undefined;
}

type Login = Pick<Account, "username" | "host" | "code">;

export function Copy({ label, value }: { label: string; value: string }) {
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

function Credentials({ account }: { account: Login }) {
    const guide = fusionSolar(useLocale());
    return (
        <>
            {account.username && (
                <Copy
                    key={account.username}
                    label={guide.username}
                    value={account.username}
                />
            )}
            {account.code && (
                <Copy
                    key={account.code}
                    label={guide.code}
                    value={account.code}
                />
            )}
        </>
    );
}

function Host({
    account,
    hosts,
    onHost,
}: {
    account: Login;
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

function Menus() {
    const guide = fusionSolar(useLocale());
    const [selected, setSelected] = useState<"current" | "older">("current");
    return (
        <div className="link-menus">
            {(["current", "older"] as const).map((key) => (
                <button
                    type="button"
                    aria-pressed={selected === key}
                    key={key}
                    onClick={() => setSelected(key)}
                >
                    {guide[key].split(" → ").map((label, i) => (
                        <span key={i}>{label}</span>
                    ))}
                </button>
            ))}
        </div>
    );
}

export function Guide({
    firm,
    account,
    act,
    hosts,
}: {
    firm?: string;
    account: Login & { step: number; deadline?: string | null };
    act?: (action: Action) => void;
    hosts: string[];
}) {
    const t = useTranslations("Connections");
    const guide = fusionSolar(useLocale());
    const { step } = account;
    const heading = useRef<HTMLHeadingElement>(null);
    const interactive = !!act;
    useEffect(() => {
        if (interactive) heading.current?.focus();
    }, [step, interactive]);
    const stages = [
        {
            title: guide.menu,
            help: guide.portal,
            fields: act && <Host account={account} hosts={hosts} />,
            aside: <Menus />,
        },
        {
            title: guide.paste,
            help: guide.password,
            fields: act ? (
                <Credentials account={account} />
            ) : (
                <p>{t("guideCopy")}</p>
            ),
        },
        {
            title: guide.scope,
            help: guide.scopeHelp,
            fields: act && (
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
                    <strong>{guide.associated}</strong>
                    <strong>{guide.portalDeadline}</strong>
                    <strong>✓ {guide.basic}</strong>
                </>
            ),
        },
        {
            title: guide.finish,
            help: guide.finishHelp(firm),
            fields: null,
            aside: (
                <>
                    <strong>{guide.portalPlants}</strong>
                    <p>☑ → » → ☑</p>
                    <strong>{guide.portalOk}</strong>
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
                act?.(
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
            {act && (
                <div className="link-actions">
                    {step > 1 && (
                        <button
                            type="button"
                            className="button secondary"
                            onClick={() =>
                                act({ action: "guide", step: step - 1 })
                            }
                        >
                            {t("previous")}
                        </button>
                    )}
                    <button type="submit" className="button">
                        {t(step === 4 ? "done" : "next")}
                    </button>
                </div>
            )}
        </form>
    );
}

const advice: Record<
    string,
    | "none"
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
    no_plants: "none",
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

type Problem = Login &
    Pick<Account, "failure" | "phase" | "owned" | "next_attempt"> & {
        plants?: Account["plants"];
    };
export function remedy(account: Problem) {
    if (
        !account.owned &&
        !(
            account.failure === "owner_disabled" &&
            account.plants?.some((p) => p.link.state === "denied")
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
export function canRetry(account: Problem) {
    return (
        !!account.failure &&
        !["quota", "busy", "shared", "listingFailed", "wrongHost"].includes(
            remedy(account),
        )
    );
}

export function Repair({
    account,
    act,
    hosts,
}: {
    account: Problem;
    act: (body: Action) => void;
    hosts: string[];
}) {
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
                {message === "owner" || message === "permission"
                    ? fusionSolar(locale)[message]
                    : t(message)}{" "}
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
                              : !account.plants?.length
                                ? "retry"
                                : "reconnect",
                    )}
                </button>
            )}
        </form>
    );
}
