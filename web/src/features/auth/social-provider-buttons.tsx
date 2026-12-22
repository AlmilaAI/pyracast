"use client";

import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { authUrl } from "@/lib/auth-api";
import { routes } from "@/lib/routes";
import { useSessionState } from "@/lib/session-client";
import { rememberProviderReturn } from "./provider-return";

type SocialProvider = "google" | "microsoft";
type SignInOptions = {
    data?: { socialaccount?: { providers?: { id: string }[] } };
};
const READ_TIMEOUT_MS = 10_000;

// Read beside the queue of session requests, so a slow answer never holds a sign-in back. Without
// cookies: a late answer would otherwise restore the CSRF cookie the sign-in replaced.
async function readSocialProviders(signal: AbortSignal) {
    const response = await fetch(authUrl("config"), {
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        signal: AbortSignal.any([signal, AbortSignal.timeout(READ_TIMEOUT_MS)]),
    });
    if (!response.ok)
        throw new Error(`Sign-in options answered ${response.status}.`);
    const { data } = (await response.json()) as SignInOptions;
    return (data?.socialaccount?.providers ?? [])
        .map(({ id }) => id)
        .filter(
            (id): id is SocialProvider => id === "google" || id === "microsoft",
        );
}

export function useSocialProviders() {
    const { data, failureCount } = useQuery({
        queryKey: ["socialProviders"],
        queryFn: ({ signal }) => readSocialProviders(signal),
        retry: true,
        staleTime: Infinity,
    });
    return { providers: data ?? [], unread: !data && failureCount > 0 };
}

export function ProvidersUnread() {
    const t = useTranslations("SocialAuth");
    return (
        <p className="muted" role="status">
            {t("providersUnread")}
        </p>
    );
}

export function SocialProviderButtons({
    process = "login",
}: {
    process?: "login" | "signup" | "connect";
}) {
    const t = useTranslations("SocialAuth");
    const csrfToken = useSessionState().session?.csrf_token ?? "";
    const { providers, unread } = useSocialProviders();
    const flow = process === "connect" ? "connect" : "login";
    const label = (
        { login: "continue", signup: "signUp", connect: "connect" } as const
    )[process];
    // A console link to return to after the sign-in; the server keeps it only when it is a console
    // path of this site.
    const next =
        flow === "login" && typeof window !== "undefined"
            ? new URLSearchParams(window.location.search).get("next")
            : null;
    if (unread) return <ProvidersUnread />;
    if (!providers.length) return null;
    return (
        <div className="social-providers">
            {providers.map((provider) => (
                <form
                    key={provider}
                    action="/api/auth/browser/v1/auth/provider/redirect"
                    method="post"
                    onSubmit={
                        process === "login" ? rememberProviderReturn : undefined
                    }
                >
                    <input
                        type="hidden"
                        name="csrfmiddlewaretoken"
                        value={csrfToken}
                    />
                    <input type="hidden" name="provider" value={provider} />
                    <input type="hidden" name="process" value={flow} />
                    {next && <input type="hidden" name="next" value={next} />}
                    <input
                        type="hidden"
                        name="callback_url"
                        value={
                            typeof window === "undefined"
                                ? ""
                                : `${window.location.origin}${routes.socialCallback()}`
                        }
                    />
                    <button
                        className={`social-provider ${provider}`}
                        type="submit"
                    >
                        <span>{t(`${label}.${provider}`)}</span>
                    </button>
                </form>
            ))}
            {providers.includes("microsoft") && (
                <p className="muted social-provider-hint">
                    {t("microsoftHint")}
                </p>
            )}
            {flow === "login" && (
                <div className="auth-divider">
                    <span>{t("emailDivider")}</span>
                </div>
            )}
        </div>
    );
}
