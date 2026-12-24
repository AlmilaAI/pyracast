"use client";
import { useTranslations } from "next-intl";
import { useEffect, useState, useSyncExternalStore } from "react";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import type { components } from "@/lib/schema";
import { Brand } from "@/ui/brand";
import { AsyncButton, useErrorMessage } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { Notice, ReadFailed } from "@/ui/ui";

type Refusal = components["schemas"]["MailRefusalOutput"];
type State =
    | { status: "ready"; refusal: Refusal }
    | { status: "unavailable" }
    | { status: "failed"; error: unknown };

function subscribeAddress(listener: () => void) {
    window.addEventListener("hashchange", listener);
    return () => window.removeEventListener("hashchange", listener);
}

// The token stays in the address, so a reload still shows the same question; browsers keep the fragment to themselves.
function linkToken() {
    return (
        new URLSearchParams(window.location.hash.slice(1)).get("token") ?? ""
    );
}

export function EmailRefusal() {
    const token = useSyncExternalStore(subscribeAddress, linkToken, () => "");
    return <Question key={token} token={token} />;
}

function Question({ token }: { token: string }) {
    const t = useTranslations("EmailRefusal");
    usePageTitle(t("pageTitle"));
    const errorMessage = useErrorMessage();
    const [attempt, setAttempt] = useState(0);
    const [state, setState] = useState<State | undefined>(
        token ? undefined : { status: "unavailable" },
    );
    useEffect(() => {
        if (!token) return;
        let active = true;
        api.post("/api/email-refusals/preview/", { body: { token } }).then(
            (refusal) => {
                if (active) setState({ status: "ready", refusal });
            },
            (error: unknown) => {
                if (!active) return;
                const unknown =
                    error instanceof ApiError && error.code === "not_found";
                setState(
                    unknown
                        ? { status: "unavailable" }
                        : { status: "failed", error },
                );
            },
        );
        return () => {
            active = false;
        };
    }, [token, attempt]);
    const refuse = async () => {
        const refusal = await api.post("/api/email-refusals/", {
            body: { token },
        });
        setState({ status: "ready", refusal });
    };
    const refused = state?.status === "ready" && state.refusal.refused;
    return (
        <main className="auth-page">
            <section className="auth-card">
                <Brand surface="light" />
                <h1>{t(refused ? "stopped" : "question")}</h1>
                {state === undefined && <p role="status">{t("loading")}</p>}
                {state?.status === "unavailable" && (
                    <Notice error>{t("unavailable")}</Notice>
                )}
                {state?.status === "failed" && (
                    <ReadFailed
                        resource={{
                            error: errorMessage(state.error),
                            retry: () => {
                                setState(undefined);
                                setAttempt((count) => count + 1);
                            },
                        }}
                    />
                )}
                {state?.status === "ready" && (
                    <>
                        <p role={refused ? "status" : undefined}>
                            {t("noMoreTo", {
                                address: state.refusal.address,
                            })}
                        </p>
                        <p>{t("forecastGoesOn")}</p>
                        {!refused && (
                            <AsyncButton
                                permitted
                                errorTitle={t("failed")}
                                onClick={refuse}
                            >
                                {t("confirm")}
                            </AsyncButton>
                        )}
                    </>
                )}
            </section>
        </main>
    );
}
