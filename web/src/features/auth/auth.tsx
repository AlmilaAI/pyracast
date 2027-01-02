"use client";
import { useLocale, useTranslations } from "next-intl";

import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { preload } from "react-dom";
import { ApiError } from "@/lib/api/errors";
import { authRequest, type AuthData, type AuthResult } from "@/lib/auth-api";
import { usePasskeySupport } from "@/lib/passkeys";
import { loadSession, signOut, useSessionState } from "@/lib/session-client";
import { isLanguage } from "@/i18n/language";
import { publicPagePath, type TranslatedPublicPage } from "@/lib/public-paths";
import {
    addressWithout,
    appQuery,
    callbackParams,
    routes,
    type SocialCallback,
} from "@/lib/routes";
import { ActionForm } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { Notice } from "@/ui/ui";
import "@/styles/dm-sans.css";
import AuthFields from "./steps/auth-fields";
import "./auth.css";
import {
    confirmProviderSignIn,
    forgetProviderLanding,
    receiveProviderReturn,
} from "./provider-return";
import {
    SocialProviderButtons,
    useSocialProviders,
} from "./social-provider-buttons";
import { PasskeySignIn } from "./passkey-sign-in";
import { usePasskeyAutofill } from "./passkey-autofill";
import { LanguageSelect } from "@/ui/language-select";
import { clearWorkspaceInvitation } from "@/features/workspace/workspace-invitation";
import { LaunchCard } from "@/features/session/app-root";
import { AuthStory } from "./steps/auth-story";
import {
    hasPendingAuth,
    isPending,
    modeForPendingFlow,
    setPendingAuth,
    takePasswordChanged,
    type AuthMessage,
    type Mode,
    type Refusal,
} from "./steps/modes";
const StagePart = lazy(() => import("./steps/stage"));

type ProviderCompletion = "signedIn" | "pending" | "refused";

// The provider's redirect back only verified the login; this request signs in. An
// authenticated answer changed the server's session, so the session store follows it even
// after the sign-in screen has gone.
async function completeProviderLogin(): Promise<ProviderCompletion> {
    try {
        const result = await authRequest("auth/provider/complete", "POST");
        if (result.meta?.is_authenticated) {
            confirmProviderSignIn();
            const session = await loadSession();
            return session.user ? "signedIn" : "pending";
        }
        return result.data?.flows?.some((flow) => flow.is_pending)
            ? "pending"
            : "refused";
    } catch {
        return "refused";
    }
}

async function completeProviderReturn(outcome: SocialCallback) {
    if (outcome === "none") return undefined;
    receiveProviderReturn(outcome === "succeeded");
    if (outcome === "failed") return undefined;
    const completed = await completeProviderLogin();
    if (completed === "refused") forgetProviderLanding();
    return completed;
}

function continuesProviderReturn(mode: Mode | undefined) {
    return mode === "socialSignup" || mode === "mfa";
}

function callbackOutcome() {
    return appQuery(new URL(window.location.href).searchParams).socialCallback;
}

function readChosenPlant(): { eic: string; name?: string } | undefined {
    if (typeof window === "undefined") return undefined;
    const valid = (raw: string | null) => {
        const c = raw?.replace(/\s+/g, "").toUpperCase();
        if (!c || !/^\d\d[XYZWTVA][0-9A-Z-]{12}[0-9A-Z]$/.test(c))
            return undefined;
        const a = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-";
        let w = 0;
        for (let i = 0; i < 15; i++) w += a.indexOf(c[i]!) * (16 - i);
        return c[15] === a[36 - ((w - 1) % 37)] ? c : undefined;
    };
    const asked = new URLSearchParams(location.search).get("plant");
    const q = valid(asked);
    const key = "pyracast.chosenPlant";
    try {
        const stored = sessionStorage.getItem(key);
        const name = sessionStorage.getItem(`${key}Name`) ?? undefined;
        // An address that names a plant, or none, outranks an earlier choice in this tab.
        if (asked !== null && stored !== q) {
            sessionStorage.removeItem(`${key}Name`);
            sessionStorage.removeItem(key);
            if (q) sessionStorage.setItem(key, q);
            return q ? { eic: q } : undefined;
        }
        const eic = valid(stored);
        return eic ? { eic, name } : undefined;
    } catch {
        return q ? { eic: q } : undefined;
    }
}

function dmLoaded() {
    if (typeof document === "undefined" || !("fonts" in document)) return true;
    for (const face of document.fonts) {
        if (
            face.family.replace(/['"]/g, "") === "DM" &&
            face.status === "loaded"
        )
            return true;
    }
    return false;
}

export function Auth({
    invitationToken,
    initialMode,
}: {
    invitationToken?: string | null;
    initialMode: "login" | "register";
}) {
    // Preload DM Sans only on the signed-out auth path (including LaunchCard) so
    // signed-in workspaces do not download it while the sign-in form keeps zero CLS.
    preload("/solar/dm.woff2", {
        as: "font",
        type: "font/woff2",
        crossOrigin: "anonymous",
    });
    const t = useTranslations("Auth");
    const security = useTranslations("Security");
    const passkeys = useTranslations("Passkeys");
    const passkeySupported = usePasskeySupport();
    const { ended } = useSessionState();
    const {
        providers: socialProviders,
        passkeyLogin: passkeyConfigured,
        pending: optionsPending,
    } = useSocialProviders();
    const locale = useLocale();
    const language = isLanguage(locale) ? locale : "en";
    const initialOutcome =
        typeof window === "undefined" ? "none" : callbackOutcome();
    const initialProbe = initialOutcome !== "none" || hasPendingAuth();
    const [mode, setMode] = useState<Mode>(initialMode);
    const [message, setMessage] = useState<AuthMessage>(() =>
        !initialProbe && takePasswordChanged() ? "passwordChanged" : "",
    );
    const social = useTranslations("SocialAuth");
    const bootRef = useRef<{
        outcome: ReturnType<typeof callbackOutcome>;
        callbackError: boolean;
        shouldProbe: boolean;
        completion: Promise<ProviderCompletion | undefined>;
    } | null>(null);
    const [socialEmail, setSocialEmail] = useState("");
    const [registrationId, setRegistrationId] = useState<string | null>(null);
    const [socialError, setSocialError] = useState(false);
    const [showPassword, setShowPassword] = useState(false);
    const [codeSentAt, setCodeSentAt] = useState(0);
    const [address, setAddress] = useState("");
    const [refusal, setRefusal] = useState<Refusal | null>(null);
    const [flows, setFlows] = useState<AuthData["flows"]>();
    const [completing, setCompleting] = useState(
        initialOutcome === "succeeded",
    );
    const [probing, setProbing] = useState(initialProbe);
    const [fontReady, setFontReady] = useState(dmLoaded);
    const [holdLaunch, setHoldLaunch] = useState(
        () => !initialProbe && !ended && (optionsPending || !fontReady),
    );
    const [chosenPlant] = useState(readChosenPlant);
    const headingRef = useRef<HTMLHeadingElement>(null);
    const pending = isPending(mode);
    if (holdLaunch && ((!optionsPending && fontReady) || ended))
        setHoldLaunch(false);
    const mfaTypes = flows?.find(
        (flow) => flow.id === "mfa_authenticate",
    )?.types;
    const passkeyMfa = mode === "mfa" && !!mfaTypes?.includes("webauthn");
    const codeMfa =
        !passkeyMfa ||
        mfaTypes?.some((type) => type === "totp" || type === "recovery_codes");
    const passkeyLogin =
        mode === "login" &&
        (passkeyConfigured ||
            Boolean(flows?.some((flow) => flow.id === "mfa_login_webauthn")));
    const autofill = usePasskeyAutofill(
        Boolean(
            passkeySupported &&
            passkeyLogin &&
            !completing &&
            !probing &&
            !holdLaunch,
        ),
        finish,
    );

    const createLabel = t("createAccount");
    const titles: Record<Mode, string> = {
        login: t(invitationToken ? "signIn" : "welcome"),
        register: createLabel,
        verify: t("verifyTitle"),
        mfa: t("twoFactor"),
        forgot: t("forgotTitle"),
        reset: t("resetTitle"),
        socialSignup: social("completeSignup"),
    };
    const screenTitle =
        pending && refusal
            ? t(`${refusal}.title`)
            : mode === "login"
              ? t("signIn")
              : titles[mode];
    usePageTitle(screenTitle);

    useEffect(() => {
        if (refusal) headingRef.current?.focus();
    }, [refusal]);

    useEffect(() => {
        if (fontReady) return;
        let active = true;
        const done = () => {
            if (active) setFontReady(true);
        };
        void document.fonts.ready
            .then(() => document.fonts.load("400 1em DM"))
            .then(done, done);
        return () => {
            active = false;
        };
    }, [fontReady]);

    // Hold LaunchCard once on initial mount while early sign-in options and DM Sans settle so
    // the screen paints without CLS; never re-enter after a form is shown, and cap the wait so
    // a stalled config or font never blocks password sign-in.
    useEffect(() => {
        if (!holdLaunch) return;
        const id = setTimeout(() => setHoldLaunch(false), 350);
        return () => clearTimeout(id);
    }, [holdLaunch]);

    function enter(next: Mode, notice: AuthMessage = "") {
        if (next !== mode) autofill.pause();
        if (!continuesProviderReturn(next)) forgetProviderLanding();
        if (next !== "socialSignup" && next !== "verify")
            setRegistrationId(null);
        setPendingAuth(isPending(next));
        setMode(next);
        setMessage(notice);
        setRefusal(null);
    }

    function restartLocally(): Promise<void> {
        forgetProviderLanding();
        setPendingAuth(false);
        setRegistrationId(null);
        setAddress("");
        enter("login");
        return Promise.resolve();
    }

    async function leave() {
        await signOut();
        await restartLocally();
    }

    async function finish(result: AuthResult) {
        if (result.meta?.is_authenticated) {
            setPendingAuth(false);
            setRegistrationId(null);
            confirmProviderSignIn();
            await loadSession();
            return;
        }
        if (result.data?.flows) setFlows(result.data.flows);
        if (result.meta?.registration_id)
            setRegistrationId(result.meta.registration_id);
        const next = modeForPendingFlow(result);
        if (next === "socialSignup" || next === "mfa") {
            enter(next);
        } else if (next === "verify") {
            enter("verify");
            setCodeSentAt(Date.now());
        } else {
            throw new ApiError(
                result.errors?.map((error) => error.message).join(" ") ||
                    t("unableSignIn"),
            );
        }
    }

    useEffect(() => {
        let active = true;
        if (!bootRef.current) {
            const outcome = callbackOutcome();
            bootRef.current = {
                outcome,
                callbackError: outcome === "failed",
                shouldProbe: outcome !== "none" || hasPendingAuth(),
                completion: completeProviderReturn(outcome),
            };
            if (outcome !== "none") {
                setPendingAuth(true);
                window.history.replaceState(
                    window.history.state,
                    "",
                    addressWithout(
                        new URL(window.location.href),
                        callbackParams,
                    ),
                );
            }
        }
        const { callbackError, shouldProbe, completion } = bootRef.current;
        if (!shouldProbe) return;
        let refused = false;
        completion
            .then(async (completed) => {
                if (completed === "signedIn") {
                    setPendingAuth(false);
                    return;
                }
                if (!active) return;
                refused = completed === "refused";
                const result = await authRequest("auth/session", "GET");
                if (!active) return;
                setFlows(result.data?.flows);
                setRegistrationId(result.meta?.registration_id ?? null);
                setSocialError(callbackError || refused);
                if (takePasswordChanged()) setMessage("passwordChanged");
                const next = modeForPendingFlow(result);
                setPendingAuth(Boolean(next));
                if (!continuesProviderReturn(next)) forgetProviderLanding();
                setCompleting(false);
                setProbing(false);
                if (next === "socialSignup") {
                    authRequest<{ email?: { email: string }[] }>(
                        "auth/provider/signup",
                        "GET",
                    )
                        .then((signup) => {
                            if (active) {
                                setSocialEmail(
                                    signup.data?.email?.[0]?.email ?? "",
                                );
                                if (signup.meta?.registration_id)
                                    setRegistrationId(
                                        signup.meta.registration_id,
                                    );
                            }
                        })
                        .catch(() => {});
                }
                if (next)
                    setMode((current) =>
                        current === "login" || current === "register"
                            ? next
                            : current,
                    );
            })
            .catch(() => {
                forgetProviderLanding();
                if (!active) return;
                setSocialError(callbackError || refused);
                setCompleting(false);
                setProbing(false);
            });
        return () => {
            active = false;
        };
    }, []);

    if (completing || holdLaunch) return <LaunchCard />;
    const showLoginPasskey = !pending && passkeySupported && passkeyLogin;
    const showEmailDivider =
        (mode === "login" || mode === "register") &&
        (socialProviders.length > 0 || showLoginPasskey);
    const showPlantChip =
        Boolean(chosenPlant) &&
        (mode === "register" || mode === "socialSignup");
    const passkeyButton = (secondFactor: boolean) => (
        <div className="pw-action">
            <PasskeySignIn
                key={`passkey-${mode}`}
                secondFactor={secondFactor}
                onResult={finish}
                onStart={autofill.pause}
                onFailure={autofill.resume}
            />
        </div>
    );
    const page = (target: TranslatedPublicPage) =>
        publicPagePath(language, target);
    return (
        <main className="auth-page">
            <div className="auth-layout">
                <AuthStory
                    homeHref={page("home")}
                    registration={
                        mode === "register" || mode === "socialSignup"
                    }
                />
                <section
                    className="auth-form-panel"
                    aria-labelledby="auth-title"
                    onSubmitCapture={autofill.pause}
                >
                    <LanguageSelect />
                    {!pending && (
                        <nav className="auth-mode-nav" aria-label={t("access")}>
                            <button
                                type="button"
                                aria-current={
                                    mode === "login" ? "page" : undefined
                                }
                                onClick={() => enter("login")}
                            >
                                {t("signIn")}
                            </button>
                            <button
                                type="button"
                                aria-current={
                                    mode === "register" ? "page" : undefined
                                }
                                onClick={() => enter("register")}
                            >
                                {t("createAccount")}
                            </button>
                        </nav>
                    )}
                    <h1 id="auth-title" ref={headingRef} tabIndex={-1}>
                        {pending && refusal
                            ? t(`${refusal}.title`)
                            : titles[mode]}
                    </h1>
                    {showPlantChip && chosenPlant && (
                        <p className="auth-chip">
                            {chosenPlant.name
                                ? t("chosenPlantNamed", {
                                      name: chosenPlant.name,
                                      eic: chosenPlant.eic,
                                  })
                                : t("chosenPlantCode", {
                                      eic: chosenPlant.eic,
                                  })}
                        </p>
                    )}
                    {mode === "register" && !showPlantChip && (
                        <p className="auth-sub">{t("trialSubline")}</p>
                    )}
                    {ended && <Notice>{security("sessionExpired")}</Notice>}
                    {socialError && (
                        <p className="notice error" role="alert">
                            {social("callbackError")}
                        </p>
                    )}
                    {(mode === "login" || mode === "register") && (
                        <div className="auth-quick">
                            <SocialProviderButtons
                                process={mode === "login" ? "login" : "signup"}
                                showDivider={false}
                            />
                            {showLoginPasskey && passkeyButton(false)}
                            {showEmailDivider && (
                                <div className="auth-divider">
                                    <span>{social("emailDivider")}</span>
                                </div>
                            )}
                        </div>
                    )}
                    {message && <p role="status">{t(message)}</p>}
                    <Suspense fallback={null}>
                        {pending && refusal ? (
                            <StagePart
                                kind="refusal"
                                refusal={refusal}
                                mode={mode}
                                providerRegistration={Boolean(registrationId)}
                                onRetry={() => setRefusal(null)}
                                onLeave={
                                    refusal === "ended" && registrationId
                                        ? restartLocally
                                        : leave
                                }
                            />
                        ) : (
                            <>
                                {mode !== "login" && mode !== "register" && (
                                    <StagePart
                                        kind="guide"
                                        mode={mode}
                                        address={address}
                                    />
                                )}
                                {passkeySupported &&
                                    passkeyMfa &&
                                    passkeyButton(true)}
                                {autofill.failed && (
                                    <Notice error>
                                        {passkeys("autofillFailed")}
                                    </Notice>
                                )}
                                {!passkeySupported &&
                                    passkeyMfa &&
                                    !codeMfa && (
                                        <Notice>
                                            {passkeys("unsupported")}
                                        </Notice>
                                    )}
                                {codeMfa && (
                                    <ActionForm
                                        key={mode}
                                        guard={false}
                                        permitted
                                        variant={
                                            passkeyMfa && passkeySupported
                                                ? "secondary"
                                                : "primary"
                                        }
                                        success={null}
                                        errorTitle={
                                            {
                                                login: t("signInFailed"),
                                                mfa: t("signInFailed"),
                                                register:
                                                    t("registrationFailed"),
                                                socialSignup:
                                                    t("registrationFailed"),
                                                verify: t("verificationFailed"),
                                                forgot: t("resetFailed"),
                                                reset: t("resetFailed"),
                                            }[mode]
                                        }
                                        submit={
                                            {
                                                login: t("signIn"),
                                                register: createLabel,
                                                verify: t("verifyEmail"),
                                                mfa: t("verifyCode"),
                                                forgot: t("sendReset"),
                                                reset: t("resetPassword"),
                                                socialSignup: createLabel,
                                            }[mode]
                                        }
                                        onSubmit={async (data) => {
                                            const payload =
                                                Object.fromEntries(data);
                                            if (
                                                (mode === "register" ||
                                                    mode === "socialSignup") &&
                                                invitationToken
                                            )
                                                payload.invitation_token =
                                                    invitationToken;
                                            if (
                                                (mode === "socialSignup" ||
                                                    mode === "verify") &&
                                                registrationId
                                            )
                                                payload.registration_id =
                                                    registrationId;
                                            if (
                                                typeof payload.email ===
                                                "string"
                                            )
                                                setAddress(payload.email);
                                            const { submitAuth } =
                                                await import("./steps/submit");
                                            const step = await submitAuth(
                                                mode,
                                                payload,
                                                t,
                                            ).catch((error: unknown) => {
                                                if (mode === "login")
                                                    autofill.resume();
                                                throw error;
                                            });
                                            if ("refusal" in step) {
                                                setMessage("");
                                                setRefusal(step.refusal);
                                                return;
                                            }
                                            if ("result" in step) {
                                                await finish(step.result);
                                                return;
                                            }
                                            enter(step.mode, step.message);
                                        }}
                                    >
                                        <AuthFields
                                            mode={mode}
                                            language={language}
                                            invitationToken={invitationToken}
                                            socialEmail={socialEmail}
                                            showPassword={showPassword}
                                            onShowPassword={setShowPassword}
                                        />
                                    </ActionForm>
                                )}
                                {mode === "verify" && (
                                    <StagePart
                                        kind="resend"
                                        key={codeSentAt}
                                        sentAt={codeSentAt}
                                        registrationId={registrationId}
                                        onSent={() => {
                                            setCodeSentAt(Date.now());
                                            setMessage("codeRequested");
                                        }}
                                    />
                                )}
                                {pending && (
                                    <StagePart
                                        kind="leave"
                                        mode={mode}
                                        onLeave={leave}
                                    />
                                )}
                            </>
                        )}
                    </Suspense>
                    {invitationToken && (
                        <button
                            type="button"
                            className="text-button"
                            onClick={() => {
                                clearWorkspaceInvitation();
                                window.location.replace(routes.workspaces());
                            }}
                        >
                            {t("notNow")}
                        </button>
                    )}
                    {mode === "login" && (
                        <button
                            type="button"
                            className="text-button"
                            onClick={() => enter("forgot")}
                        >
                            {t("forgotPassword")}
                        </button>
                    )}
                    <nav
                        aria-label={t("publicLinks")}
                        className="auth-public-links"
                    >
                        <a href={page("home")}>{t("homepage")}</a>
                        <a href={page("terms")}>{t("terms")}</a>
                        <a href={page("privacy")}>{t("privacy")}</a>
                        <a href={page("data-processing")}>
                            {t("dataProcessing")}
                        </a>
                        <a href={page("contact")}>{t("contact")}</a>
                    </nav>
                </section>
            </div>
        </main>
    );
}
