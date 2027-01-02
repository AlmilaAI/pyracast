import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import { formatDay, plantDay } from "@/lib/format/time";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { ConfirmAction } from "@/ui/action";
import { LinkLine } from "@/ui/plant-link";
import { Notice } from "@/ui/ui";
import {
    Guide,
    canRetry,
    remedy,
    field,
    Choose,
    Repair,
    type Account,
    type Dashboard,
    type Task,
} from "./setup";

function plantCount(account: Account) {
    return new Set(account.plants.map((p) => p.plant)).size;
}

function Status({ account }: { account: Account }) {
    const t = useTranslations("Connections");
    const { plants } = account;
    const lost = plants.find((p) => p.link.state === "lost");
    if (lost) return <LinkLine link={lost.link} />;
    const denied = new Set(
        plants.filter((p) => p.link.state === "denied").map((p) => p.plant),
    ).size;
    if (denied) return t("deniedCount", { count: denied });
    if (account.failure) return t(remedy(account));
    if (account.phase !== "active" && !plants.length) return t("resume");
    const silent = plants.filter((p) => p.link.state === "silent").length;
    if (silent) return t("silentCount", { count: silent });
    const oldest = plants.toSorted((a, b) =>
        (a.link.last ?? "").localeCompare(b.link.last ?? ""),
    )[0];
    return oldest && <LinkLine link={oldest.link} />;
}

export function Accounts({
    tenant,
    data,
}: {
    tenant: number;
    data: Dashboard;
}) {
    const t = useTranslations("Connections");
    const { accounts, plants } = data;
    const linked = new Set(
        accounts.flatMap((a) => a.plants.map((p) => p.plant)),
    );
    const unlinked = plants.filter((p) => !linked.has(p.id));
    return (
        <section className="panel">
            <div className="link-bar">
                <h2>{t("links")}</h2>
                <AppLink
                    className="button"
                    href={routes.settings(tenant, "new")}
                >
                    {t("start")}
                </AppLink>
            </div>
            {accounts.map((account) => (
                <AppLink
                    className="link-row"
                    key={account.id}
                    href={routes.settings(tenant, account.id)}
                >
                    <strong>
                        FusionSolar
                        {accounts.length > 1 &&
                            account.username &&
                            ` · ${account.username}`}
                    </strong>
                    <span>{t("plants", { count: plantCount(account) })}</span>
                    <Status account={account} />
                    {canRetry(account) && (
                        <strong>
                            {t(account.plants.length ? "reconnect" : "retry")}
                        </strong>
                    )}
                    <span className="capacity-chevron" aria-hidden="true" />
                </AppLink>
            ))}
            {unlinked.length > 0 && (
                <details>
                    <summary>
                        {t("without", { count: unlinked.length })}
                    </summary>
                    {unlinked.map((p) => (
                        <p key={p.id}>{p.name}</p>
                    ))}
                </details>
            )}
            {plants.some((p) => p.restricted) && (
                <Notice>{t("restricted")}</Notice>
            )}
        </section>
    );
}

function Remove({
    account,
    act,
    plant,
}: Task & { plant?: Account["plants"][number] }) {
    const t = useTranslations("Connections");
    const [confirm, setConfirm] = useState(false);
    const count = plant ? 1 : plantCount(account);
    const label = t(plant ? "unlink" : count ? "remove" : "cancelSetup");
    return confirm ? (
        <ConfirmAction
            label={label}
            cancel={t("cancel")}
            confirm={label}
            confirming={label}
            pending={false}
            onCancel={() => setConfirm(false)}
            onConfirm={() =>
                act(
                    plant
                        ? { action: "unlink", station: plant.code }
                        : { action: "remove" },
                )
            }
        >
            {plant && `${plant.name} · `}
            {count ? t("removeHelp", { count }) : label}
        </ConfirmAction>
    ) : (
        <button
            className="text-button link-remove"
            onClick={() => setConfirm(true)}
        >
            {label}
        </button>
    );
}

function Manage({ account, act, tenant }: Task & { tenant: number }) {
    const t = useTranslations("Connections");
    const locale = useLocale();
    const [extend, setExtend] = useState(false);
    return (
        <>
            <section className="panel">
                <div className="link-bar">
                    {!account.failure && <Status account={account} />}
                    {account.deadline && (
                        <span>
                            {t("ends", {
                                date: formatDay(locale, account.deadline),
                            })}
                        </span>
                    )}
                    <span>{t("plants", { count: plantCount(account) })}</span>
                </div>
                {account.owned &&
                    (!account.failure ||
                        account.failure === "listing_failed") && (
                        <div className="button-group">
                            <button
                                className="button secondary"
                                onClick={() => act({ action: "check" })}
                            >
                                {t("choose")}
                            </button>
                            <button
                                className="button secondary"
                                onClick={() => setExtend(!extend)}
                            >
                                {t("extend")}
                            </button>
                        </div>
                    )}
                {extend && (
                    <form
                        onSubmit={(e) => {
                            e.preventDefault();
                            act({
                                action: "extend",
                                deadline: field(
                                    new FormData(e.currentTarget),
                                    "deadline",
                                ),
                            });
                        }}
                    >
                        <p>{t("extendHelp")}</p>
                        <label>
                            {t("deadline")}
                            <input
                                type="date"
                                name="deadline"
                                min={plantDay("Europe/Istanbul", 1)}
                                required
                            />
                        </label>
                        <button type="submit" className="button">
                            {t("save")}
                        </button>
                    </form>
                )}
            </section>
            <section className="panel">
                {account.plants.map((p) => (
                    <div className="link-row" key={p.code}>
                        <AppLink href={routes.plant(tenant, p.site)}>
                            {p.name}
                        </AppLink>
                        <span className="fine">{p.station}</span>
                        {p.missing && <span>{t("missing")}</span>}
                        {p.missing && account.owned && (
                            <Remove account={account} act={act} plant={p} />
                        )}
                        <LinkLine link={p.link} />
                    </div>
                ))}
            </section>
        </>
    );
}

export function Details({
    account,
    act,
    tenant,
    data,
}: Task & { tenant: number; data: Dashboard }) {
    const t = useTranslations("Connections");
    const props = { account, act };
    const repair = account.failure;
    const rechecking =
        !repair && account.plants.some((p) => p.link.state === "denied");
    return (
        <>
            <div className="page-heading">
                <h1>Huawei FusionSolar</h1>
            </div>
            {repair && <Repair {...props} hosts={data.hosts} />}
            {account.phase === "guide" && (
                <Guide {...props} hosts={data.hosts} />
            )}
            {account.phase === "choose" && (
                <Choose {...props} plants={data.plants} />
            )}
            {!repair &&
                (rechecking ||
                    account.phase === "checking" ||
                    account.phase === "reconnect") && (
                    <Notice>
                        {t(
                            account.phase === "checking"
                                ? "checking"
                                : "checkingAgain",
                        )}
                    </Notice>
                )}
            {account.phase === "checking" && account.plants.length > 0 && (
                <button
                    className="button secondary"
                    onClick={() => act({ action: "cancel" })}
                >
                    {t("cancel")}
                </button>
            )}
            {account.phase === "active" && (
                <Manage {...props} tenant={tenant} />
            )}
            <Remove {...props} />
        </>
    );
}
