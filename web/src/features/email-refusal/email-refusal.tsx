"use client";
import { useTranslations } from "next-intl";
import { useEffect, useState, useSyncExternalStore } from "react";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { Brand } from "@/ui/brand";
import { ActionForm, AsyncButton, Field, useErrorMessage } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { Notice, ReadFailed } from "@/ui/ui";

type State =
    | { status: "single"; address: string; refused: boolean }
    | { status: "shared" }
    | { status: "received"; address: string }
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
    const bootstrap = useTranslations("Bootstrap");
    const errorMessage = useErrorMessage();
    const [attempt, setAttempt] = useState(0);
    const [address, setAddress] = useState("");
    const [state, setState] = useState<State | undefined>(
        token ? undefined : { status: "unavailable" },
    );
    useEffect(() => {
        if (!token) return;
        let active = true;
        api.post("/api/email-refusals/preview/", { body: { token } }).then(
            (preview) => {
                if (!active) return;
                setState(
                    preview.address
                        ? {
                              status: "single",
                              address: preview.address,
                              refused: preview.refused,
                          }
                        : { status: "shared" },
                );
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
    const refuseSingle = async () => {
        const result = await api.post("/api/email-refusals/", {
            body: { token },
        });
        if (result.address) {
            setState({
                status: "single",
                address: result.address,
                refused: result.refused,
            });
        }
    };
    const refuseShared = async () => {
        const cleaned = address.trim();
        await api.post("/api/email-refusals/", {
            body: { token, address: cleaned },
        });
        setState({ status: "received", address: cleaned });
    };
    const heading =
        state?.status === "single" && state.refused
            ? t("stopped")
            : state?.status === "received"
              ? t("receivedTitle")
              : t("question");
    usePageTitle(heading);
    return (
        <main className="auth-page">
            <section className="auth-card">
                <Brand surface="light" />
                <h1>{heading}</h1>
                {state === undefined && (
                    <p role="status">{bootstrap("loading")}</p>
                )}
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
                {state?.status === "single" && (
                    <>
                        <p role={state.refused ? "status" : undefined}>
                            {t("noMoreTo", { address: state.address })}
                        </p>
                        <p>{t("forecastGoesOn")}</p>
                        {!state.refused && (
                            <AsyncButton permitted onClick={refuseSingle}>
                                {t("confirm")}
                            </AsyncButton>
                        )}
                    </>
                )}
                {state?.status === "shared" && (
                    <>
                        <p>{t("enterOwnAddress")}</p>
                        <p>{t("forecastGoesOn")}</p>
                        <ActionForm
                            permitted
                            submit={t("confirm")}
                            success={null}
                            onSubmit={refuseShared}
                        >
                            <Field
                                label={t("addressLabel")}
                                name="address"
                                type="email"
                                autoComplete="email"
                                autoCapitalize="none"
                                autoCorrect="off"
                                value={address}
                                onChange={(event) =>
                                    setAddress(event.currentTarget.value)
                                }
                                required
                            />
                        </ActionForm>
                    </>
                )}
                {state?.status === "received" && (
                    <>
                        <p role="status">
                            {t("receivedNote", { address: state.address })}
                        </p>
                        <p>{t("forecastGoesOn")}</p>
                    </>
                )}
            </section>
        </main>
    );
}
