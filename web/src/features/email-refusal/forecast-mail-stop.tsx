"use client";
import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";
import { api } from "@/lib/api/client";
import { useLinkToken } from "@/lib/link-token";
import { Brand } from "@/ui/brand";
import { ActionForm, Field } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { Notice } from "@/ui/ui";

type State =
    | { status: "loading" | "unavailable" | "received" }
    | { status: "ready"; needsAddress: boolean };

export function ForecastMailStop() {
    const token = useLinkToken();
    return <StopForm key={token} token={token} />;
}

function StopForm({ token }: { token: string }) {
    const t = useTranslations("ForecastMailStop");
    const [state, setState] = useState<State>(() => ({
        status: token ? "loading" : "unavailable",
    }));
    usePageTitle(t("title"));
    useEffect(() => {
        if (!token || token === "preview") return;
        let active = true;
        void api
            .post("/api/forecast-email/stop/preview/", { body: { token } })
            .then(
                ({ needs_address }) => {
                    if (active)
                        setState({
                            status: "ready",
                            needsAddress: needs_address,
                        });
                },
                () => {
                    if (active) setState({ status: "unavailable" });
                },
            );
        return () => {
            active = false;
        };
    }, [token]);
    return (
        <main className="auth-page">
            <section className="auth-card">
                <Brand surface="light" />
                <h1>{t("title")}</h1>
                {token === "preview" && <Notice>{t("preview")}</Notice>}
                {token !== "preview" && state.status === "loading" && (
                    <p role="status">{t("loading")}</p>
                )}
                {state.status === "unavailable" && (
                    <Notice error>{t("unavailable")}</Notice>
                )}
                {state.status === "received" && (
                    <p role="status">{t("received")}</p>
                )}
                {state.status === "ready" && (
                    <ActionForm
                        permitted
                        guard={false}
                        submit={t("confirm")}
                        success={null}
                        onSubmit={async (data) => {
                            const entered = data.get("address");
                            const address =
                                typeof entered === "string"
                                    ? entered.trim()
                                    : "";
                            await api.post("/api/forecast-email/stop/", {
                                body: { token, address },
                            });
                            setState({ status: "received" });
                        }}
                    >
                        <p>{state.needsAddress ? t("shared") : t("single")}</p>
                        {state.needsAddress && (
                            <Field
                                label={t("address")}
                                name="address"
                                type="email"
                                autoComplete="email"
                                required
                            />
                        )}
                    </ActionForm>
                )}
            </section>
        </main>
    );
}
