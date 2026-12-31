"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { formatDay } from "@/lib/format/time";
import { useLinkToken } from "@/lib/link-token";
import { Brand } from "@/ui/brand";
import { ActionForm, AsyncButton, Field, useErrorMessage } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { RadioGroup } from "@/ui/radio-group";
import { Notice, ReadFailed } from "@/ui/ui";

type State =
    | { status: "asking"; addresses: string[] }
    | {
          status: "stopped";
          address: string;
          day: string | null;
          pressed: boolean;
      }
    | { status: "unavailable" }
    | { status: "failed"; error: unknown };

export function EmailRefusal() {
    const token = useLinkToken();
    return <Question key={token} token={token} />;
}

function Question({ token }: { token: string }) {
    const t = useTranslations("EmailRefusal");
    const bootstrap = useTranslations("Bootstrap");
    const locale = useLocale();
    const errorMessage = useErrorMessage();
    const headingRef = useRef<HTMLHeadingElement>(null);
    const [attempt, setAttempt] = useState(0);
    const [choice, setChoice] = useState("");
    const [typed, setTyped] = useState("");
    const [state, setState] = useState<State | undefined>(
        token ? undefined : { status: "unavailable" },
    );
    useEffect(() => {
        if (!token) return;
        let active = true;
        api.post("/api/email-refusals/preview/", { body: { token } }).then(
            ({ addresses, refused_on: day }) => {
                if (!active) return;
                const [address] = addresses;
                setState(
                    address && day
                        ? { status: "stopped", address, day, pressed: false }
                        : { status: "asking", addresses },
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
    const pressed = state?.status === "stopped" && state.pressed;
    useEffect(() => {
        if (pressed) headingRef.current?.focus();
    }, [pressed]);
    const refuse = async (
        whom: { choice: number } | { address: string },
        shown: string,
    ) => {
        const answer = await api.post("/api/email-refusals/", {
            body: { token, ...whom },
        });
        setState({
            status: "stopped",
            address: answer.addresses[0] ?? shown,
            day: answer.refused_on,
            pressed: true,
        });
    };
    const typedForm = (
        <ActionForm
            permitted
            submit={t("confirm")}
            success={null}
            onSubmit={() => refuse({ address: typed.trim() }, typed.trim())}
        >
            <Field
                label={t("addressLabel")}
                name="address"
                type="email"
                autoComplete="email"
                autoCapitalize="none"
                autoCorrect="off"
                value={typed}
                onChange={(event) => setTyped(event.currentTarget.value)}
                required
            />
        </ActionForm>
    );
    const otherAddress = (
        <details>
            <summary>{t("otherAddress")}</summary>
            {typedForm}
        </details>
    );
    usePageTitle(t("question"));
    return (
        <main className="auth-page">
            <section className="auth-card">
                <Brand surface="light" />
                {state?.status === "stopped" ? (
                    <h1 ref={headingRef} tabIndex={-1} className="auth-answer">
                        {t.rich("stopped", {
                            address: state.address,
                            whole: (address) => <span>{address}</span>,
                        })}
                    </h1>
                ) : (
                    <h1>{t("question")}</h1>
                )}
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
                {state?.status === "asking" && (
                    <Asking
                        addresses={state.addresses}
                        choice={choice}
                        onChoose={setChoice}
                        refuse={refuse}
                        typedForm={typedForm}
                        otherAddress={otherAddress}
                    />
                )}
                {state?.status === "stopped" && (
                    <>
                        <p>{t("forecastGoesOn")}</p>
                        {state.day && (
                            <p>
                                {t("asked", {
                                    day: formatDay(locale, state.day, "long"),
                                })}
                            </p>
                        )}
                        {!state.pressed && otherAddress}
                    </>
                )}
            </section>
        </main>
    );
}

function Asking({
    addresses,
    choice,
    onChoose,
    refuse,
    typedForm,
    otherAddress,
}: {
    addresses: string[];
    choice: string;
    onChoose: (choice: string) => void;
    refuse: (whom: { choice: number }, shown: string) => Promise<void>;
    typedForm: React.ReactNode;
    otherAddress: React.ReactNode;
}) {
    const t = useTranslations("EmailRefusal");
    const [only, another] = addresses;
    if (!only)
        return (
            <>
                <p>{t("noMoreToTyped")}</p>
                {typedForm}
            </>
        );
    if (!another)
        return (
            <>
                <p>{t("noMoreTo", { address: only })}</p>
                <AsyncButton
                    permitted
                    onClick={() => refuse({ choice: 0 }, only)}
                >
                    {t("confirm")}
                </AsyncButton>
                {otherAddress}
            </>
        );
    return (
        <>
            <p>{t("noMoreToChosen")}</p>
            <ActionForm
                permitted
                submit={t("confirm")}
                success={null}
                onSubmit={() =>
                    refuse(
                        { choice: Number(choice) },
                        addresses[Number(choice)] ?? "",
                    )
                }
            >
                <RadioGroup
                    name="choice"
                    legend={t("addressLabel")}
                    value={choice}
                    options={addresses.map(
                        (address, index) => [String(index), address] as const,
                    )}
                    required
                    onChange={onChoose}
                />
            </ActionForm>
            {otherAddress}
        </>
    );
}
