"use client";

import { useLocale, useTranslations } from "next-intl";
import {
    useCallback,
    useEffect,
    useEffectEvent,
    useRef,
    useState,
} from "react";
import { ApiError, displayMessage, UnconfirmedError } from "@/lib/api/errors";
import { authRequest } from "@/lib/auth-api";
import { refreshExpiredSession } from "./security-reauthentication";
import { StepUpPrompt, useStepUp } from "./step-up";
import { AuthenticatorSetup } from "./authenticator-setup";
import { RecoveryCodes } from "./recovery-codes";
import { ConfirmStep } from "./two-factor/confirm-step";
import { EnabledPanel } from "./two-factor/enabled-panel";
import { LoadError } from "./two-factor/load-error";
import {
    parseAuthenticators,
    type AuthenticatorFactsInput,
    type Facts,
    type StatusNotice,
    type TwoFactorView,
} from "./two-factor/model";
import { TwoFactorStatusTag } from "./two-factor/status-tag";
import { UnconfirmedTitle, useWriteErrorMessage } from "@/ui/form";

type Feedback = { text: string; locale: string } | { lost: UnconfirmedError };
type Action = "setup" | "activate" | "replace" | "remove";

// The server answered and changed nothing.
function refused(failure: unknown) {
    return (
        failure instanceof ApiError &&
        failure.status >= 400 &&
        failure.status < 500
    );
}

export function TwoFactorSettings({
    email,
    onTotpChange,
}: {
    email: string;
    onTotpChange: () => void;
}) {
    const t = useTranslations("Security");
    const locale = useLocale();
    const stepUp = useStepUp();
    const [view, setView] = useState<TwoFactorView>({ kind: "loading" });
    const [loadCount, setLoadCount] = useState(0);
    const [running, setRunning] = useState<Action>();
    const [setupCode, setSetupCode] = useState("");
    const [notice, setNotice] = useState<StatusNotice>();
    const [error, setError] = useState<Feedback>();
    const [codeError, setCodeError] = useState<{
        text: string;
        locale: string;
    }>();
    const writeErrorMessage = useWriteErrorMessage();
    const stepHeadingRef = useRef<HTMLHeadingElement>(null);
    const titleRef = useRef<HTMLHeadingElement>(null);
    const errorRef = useRef<HTMLDivElement>(null);
    const inFlight = useRef(false);

    const show = useCallback((next: TwoFactorView) => {
        setView(next);
        requestAnimationFrame(() => stepHeadingRef.current?.focus());
    }, []);

    const fail = useCallback(
        (message: string, failure?: unknown) => {
            setError(
                failure instanceof UnconfirmedError
                    ? { lost: failure }
                    : { text: message, locale },
            );
            requestAnimationFrame(() => errorRef.current?.focus());
        },
        [locale],
    );

    async function readFacts() {
        const result = await authRequest<AuthenticatorFactsInput[]>(
            "account/authenticators",
            "GET",
        );
        if (result.status === 401)
            await refreshExpiredSession(t("sessionExpired"));
        return parseAuthenticators(result.data);
    }

    const loadFacts = useEffectEvent(readFacts);

    useEffect(() => {
        let active = true;
        loadFacts()
            .then(({ totpEnabled, facts }) => {
                if (active)
                    setView(
                        totpEnabled
                            ? { kind: "enabled", facts }
                            : { kind: "disabled" },
                    );
            })
            .catch((failure: unknown) => {
                if (active)
                    setView({
                        kind: "loadError",
                        message: displayMessage(failure, ""),
                    });
            });
        return () => {
            active = false;
        };
    }, [loadCount]);

    // Codes shown once must reach the screen even when the list cannot be read after them.
    const currentFacts = () =>
        readFacts().then(
            ({ facts }) => facts,
            (): Facts => ({}),
        );

    // A change whose answer was lost may have committed: the list says what the account holds.
    async function reconcile(action: Action) {
        if (action === "activate" || action === "remove") onTotpChange();
        try {
            const { totpEnabled, facts } = await readFacts();
            if (totpEnabled) {
                setSetupCode("");
                setView({ kind: "enabled", facts });
            } else if (action !== "activate") setView({ kind: "disabled" });
        } catch {
            setView({ kind: "loadError" });
        }
    }

    async function run(action: Action, work: () => Promise<void>) {
        if (inFlight.current) return;
        inFlight.current = true;
        setRunning(action);
        setNotice(undefined);
        setError(undefined);
        setCodeError(undefined);
        try {
            await work();
        } catch (failure) {
            if (failure instanceof ApiError && failure.fields.code)
                setCodeError({ text: failure.fields.code, locale });
            fail(displayMessage(failure, t("loadFailed")), failure);
            if (action !== "setup" && !refused(failure))
                await reconcile(action);
        } finally {
            inFlight.current = false;
            setRunning(undefined);
        }
    }

    const startSetup = (): Promise<void> =>
        run("setup", async () => {
            const result = await authRequest(
                "account/authenticators/totp",
                "GET",
            );
            if (!(await stepUp.confirmed(result, startSetup))) return;
            const { secret, totp_url: totpUrl } = result.meta ?? {};
            if (result.status === 200 || !secret || !totpUrl) {
                setLoadCount((count) => count + 1);
                return;
            }
            setSetupCode("");
            show({ kind: "enrolling", secret, totpUrl });
        });

    const activate = (
        enrolling: Extract<TwoFactorView, { kind: "enrolling" }>,
        code: string,
    ): Promise<void> =>
        run("activate", async () => {
            const result = await authRequest(
                "account/authenticators/totp",
                "POST",
                { code },
            );
            // A confirmation that lapsed while the code was typed asks for it again; the code
            // has expired by then, so the setup asks for a fresh one.
            const fresh = () => {
                setSetupCode("");
                setNotice("enterFreshCode");
                show(enrolling);
                return Promise.resolve();
            };
            if (!(await stepUp.confirmed(result, fresh))) return;
            onTotpChange();
            setSetupCode("");
            const facts = await currentFacts();
            setNotice("authenticatorActivated");
            const codes = result.meta?.recovery_codes;
            show(
                codes?.length
                    ? { kind: "codes", facts, codes }
                    : { kind: "enabled", facts },
            );
        });

    const replaceCodes = (): Promise<void> =>
        run("replace", async () => {
            const result = await authRequest(
                "account/authenticators/recovery-codes",
                "POST",
                {},
            );
            if (!(await stepUp.confirmed(result, replaceCodes))) return;
            const facts = await currentFacts();
            setNotice("codesReplaced");
            show({
                kind: "codes",
                facts,
                codes: result.data?.unused_codes ?? [],
            });
        });

    const remove = (): Promise<void> =>
        run("remove", async () => {
            const result = await authRequest(
                "account/authenticators/totp",
                "DELETE",
            );
            if (!(await stepUp.confirmed(result, remove))) return;
            onTotpChange();
            setSetupCode("");
            setNotice("authenticatorRemoved");
            show({ kind: "disabled" });
        });

    async function copy(text: string, copied: StatusNotice) {
        setError(undefined);
        try {
            if (!navigator.clipboard?.writeText) throw new Error();
            await navigator.clipboard.writeText(text);
            setNotice(copied);
        } catch {
            fail(t("copyFailed"));
        }
    }

    const facts: Facts = "facts" in view ? view.facts : {};
    const busy = running !== undefined || view.kind === "loading";
    const activeError =
        error && "lost" in error
            ? writeErrorMessage(error.lost)
            : error?.locale === locale
              ? error.text
              : undefined;
    const activeCodeError =
        codeError?.locale === locale ? codeError.text : undefined;

    return (
        <section className="panel narrow" aria-busy={busy || undefined}>
            <div className="mfa-header">
                <h2 ref={titleRef} tabIndex={-1}>
                    {t("twoFactor")}
                </h2>
                <TwoFactorStatusTag view={view} />
            </div>
            {notice && (
                <div className="notice" role="status">
                    {t(notice)}
                </div>
            )}
            {activeError && (
                <div
                    ref={errorRef}
                    className="notice error"
                    role="alert"
                    tabIndex={-1}
                >
                    {error && "lost" in error ? (
                        <>
                            <UnconfirmedTitle error={error.lost} />
                            <p>{activeError}</p>
                        </>
                    ) : (
                        activeError
                    )}
                </div>
            )}
            <StepUpPrompt
                stepUp={stepUp}
                email={email}
                onError={(message) => fail(message)}
            />
            {view.kind === "loading" && (
                <div role="status">
                    <p>{t("loading")}</p>
                    <div className="loading-indicator" aria-hidden="true" />
                </div>
            )}
            {view.kind === "loadError" && (
                <LoadError
                    message={view.message}
                    busy={busy}
                    onRetry={() => {
                        setError(undefined);
                        setView({ kind: "loading" });
                        setLoadCount((count) => count + 1);
                    }}
                />
            )}
            {!stepUp.pending && view.kind === "disabled" && (
                <div className="mfa-actions">
                    <button
                        className="button"
                        type="button"
                        disabled={busy}
                        onClick={() => void startSetup()}
                    >
                        {running === "setup"
                            ? t("working")
                            : t("setupAuthenticator")}
                    </button>
                </div>
            )}
            {!stepUp.pending && view.kind === "enrolling" && (
                <AuthenticatorSetup
                    headingRef={stepHeadingRef}
                    secret={view.secret}
                    totpUrl={view.totpUrl}
                    code={setupCode}
                    onCodeChange={setSetupCode}
                    error={activeCodeError}
                    busy={busy}
                    verifying={running === "activate"}
                    onCopyKey={() => void copy(view.secret, "setupKeyCopied")}
                    onActivate={() => {
                        const code = setupCode.trim();
                        if (!code) {
                            setCodeError({ text: t("enterCode"), locale });
                            return;
                        }
                        void activate(view, code);
                    }}
                    onCancel={() => {
                        setSetupCode("");
                        setError(undefined);
                        setCodeError(undefined);
                        show({ kind: "disabled" });
                    }}
                />
            )}
            {!stepUp.pending && view.kind === "enabled" && (
                <EnabledPanel
                    facts={view.facts}
                    busy={busy}
                    onReplace={() => show({ kind: "confirmReplace", facts })}
                    onRemove={() => show({ kind: "confirmRemove", facts })}
                />
            )}
            {view.kind === "codes" && (
                <RecoveryCodes
                    headingRef={stepHeadingRef}
                    codes={view.codes}
                    busy={busy}
                    onCopy={() =>
                        void copy(view.codes.join("\n"), "codesCopied")
                    }
                    onDownload={() => {
                        setError(undefined);
                        setNotice(undefined);
                    }}
                    onAcknowledge={() => {
                        setError(undefined);
                        setNotice(undefined);
                        setView({ kind: "enabled", facts });
                        requestAnimationFrame(() => titleRef.current?.focus());
                    }}
                />
            )}
            {!stepUp.pending && view.kind === "confirmReplace" && (
                <ConfirmStep
                    headingRef={stepHeadingRef}
                    action="replace"
                    busy={busy}
                    working={running === "replace"}
                    onConfirm={() => void replaceCodes()}
                    onCancel={() => show({ kind: "enabled", facts })}
                />
            )}
            {!stepUp.pending && view.kind === "confirmRemove" && (
                <ConfirmStep
                    headingRef={stepHeadingRef}
                    action="remove"
                    busy={busy}
                    working={running === "remove"}
                    onConfirm={() => void remove()}
                    onCancel={() => show({ kind: "enabled", facts })}
                />
            )}
        </section>
    );
}
