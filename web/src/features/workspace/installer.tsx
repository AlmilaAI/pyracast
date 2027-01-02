"use client";
import { useEffect, useState, type ReactNode } from "react";
import { useLocale, useTranslations } from "next-intl";
import { formatDay, plantDay } from "@/lib/format/time";
import type { components } from "@/lib/schema";
import { useLinkToken } from "@/lib/link-token";
import { Brand } from "@/ui/brand";
import { Notice } from "@/ui/ui";
import { Guide, Repair } from "./connections/guide";
import "./connections/connections.css";
import type { Action } from "./connections/setup";

type Preview = components["schemas"]["InstallerOutput"];
type Submit = Omit<components["schemas"]["InstallerInput"], "token">;
type State =
    | { kind: "loading" | "closed" | "failed" }
    | { kind: "ready" | "saving"; page: Preview };

function Frame({ children }: { children: ReactNode }) {
    return (
        <main className="installer-page">
            <Brand surface="light" />
            {children}
        </main>
    );
}

export function PublicGuide() {
    const t = useTranslations("Connections");
    return (
        <Frame>
            <h1>{t("guideTitle")}</h1>
            <div className="link-task">
                {[1, 2, 3, 4].map((step) => (
                    <Guide key={step} account={{ step }} hosts={[]} />
                ))}
            </div>
        </Frame>
    );
}

function Steps({
    page,
    submit,
}: {
    page: Preview;
    submit: (body: Submit) => void;
}) {
    const t = useTranslations("Connections");
    const [draft, setDraft] = useState<{
        step: number;
        host?: string;
        deadline?: string;
    }>({ step: 1, host: page.host });
    function act(action: Action) {
        if (action.action === "guide" && action.step) {
            setDraft({
                ...draft,
                step: action.step,
                host: action.host ?? draft.host,
                deadline: action.step === 4 ? action.deadline : draft.deadline,
            });
        } else
            submit({
                revision: page.revision,
                host: action.action === "check" ? draft.host : action.host,
                deadline:
                    action.action === "check"
                        ? draft.deadline
                        : action.deadline,
            });
    }
    switch (page.phase) {
        case "inspected":
            return <Notice>{t("inspectionSaved")}</Notice>;
        case "done":
            return <Notice>{t("success")}</Notice>;
        case "silent":
            return (
                <section className="panel">
                    <p>{t("inspect", { site: page.site ?? "" })}</p>
                    <button
                        className="button"
                        onClick={() => submit({ revision: page.revision })}
                    >
                        {t("inspected")}
                    </button>
                </section>
            );
        case "checking":
            return (
                <Notice>
                    {t(
                        page.failure === "daily_cap"
                            ? "quota"
                            : page.failure
                              ? "busy"
                              : "checkingAgain",
                    )}
                </Notice>
            );
        case "repair":
            return (
                <>
                    {page.site && <h2>{page.site}</h2>}
                    <Repair
                        account={{
                            ...page,
                            owned: true,
                            failure: page.failure ?? "",
                            phase: page.host ? "checking" : "active",
                            next_attempt: null,
                        }}
                        hosts={page.hosts ?? []}
                        act={act}
                    />
                </>
            );
        case "guide":
            return (
                <Guide
                    firm={page.firm}
                    account={{ ...page, ...draft }}
                    act={act}
                    hosts={page.hosts ?? []}
                />
            );
    }
}

export function Installer() {
    const token = useLinkToken();
    return <Invitation key={token} token={token} />;
}

function Invitation({ token }: { token: string }) {
    const t = useTranslations("Connections");
    const locale = useLocale();
    const [state, setState] = useState<State>({ kind: "loading" });
    const [request, setRequest] = useState<Submit>({});
    useEffect(() => {
        const controller = new AbortController();
        let timer: number | undefined;
        async function read(body: Submit) {
            try {
                if (!token) {
                    setState({ kind: "closed" });
                    return;
                }
                const result = await fetch("/api/installer/", {
                    method: "POST",
                    credentials: "omit",
                    cache: "no-store",
                    referrerPolicy: "no-referrer",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ token, ...body }),
                    signal: controller.signal,
                });
                if (result.status === 404) {
                    setState({ kind: "closed" });
                    return;
                }
                if (!result.ok) throw new Error();
                const page: Preview = await result.json();
                if (controller.signal.aborted) return;
                setState({ kind: "ready", page });
                if (page.phase !== "done" && page.phase !== "inspected")
                    timer = window.setTimeout(
                        () => void read({}),
                        page.phase === "checking" && !page.failure
                            ? 2000
                            : 15000,
                    );
            } catch {
                if (controller.signal.aborted) return;
                setState((old) =>
                    "page" in old
                        ? { kind: "ready", page: old.page }
                        : { kind: "failed" },
                );
                timer = window.setTimeout(() => void read({}), 15000);
            }
        }
        void read(request);
        return () => {
            controller.abort();
            window.clearTimeout(timer);
        };
    }, [request, token]);
    if (!("page" in state))
        return (
            <Frame>
                <h1>FusionSolar</h1>
                {state.kind === "closed" ? (
                    <Notice>{t("closed")}</Notice>
                ) : state.kind === "failed" ? (
                    <button className="button" onClick={() => setRequest({})}>
                        {t("retry")}
                    </button>
                ) : (
                    <progress />
                )}
            </Frame>
        );
    const { page } = state;
    return (
        <Frame>
            <h1>{t("requested", { firm: page.firm })}</h1>
            {page.phase === "guide" && <p>{t("readOnly")}</p>}
            <fieldset className="link-task" disabled={state.kind === "saving"}>
                <Steps
                    key={page.revision}
                    page={page}
                    submit={(body) => {
                        setState({ kind: "saving", page });
                        setRequest(body);
                    }}
                />
            </fieldset>
            {page.phase !== "done" && page.phase !== "inspected" && (
                <p className="fine">
                    {t("valid", {
                        date: formatDay(
                            locale,
                            plantDay(
                                "Europe/Istanbul",
                                0,
                                new Date(page.expires),
                            ),
                        ),
                    })}
                </p>
            )}
        </Frame>
    );
}
