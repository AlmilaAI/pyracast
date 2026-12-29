"use client";

import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { routes } from "@/lib/routes";
import { useSessionState } from "@/lib/session-client";
import {
    answeredSocialProviders,
    readSocialProviders,
    type SocialProvider,
} from "@/lib/social-providers";
import { rememberProviderReturn } from "./provider-return";

const providerIcon: Record<SocialProvider, string> = {
    google: "/identity/google.png",
    microsoft: "/identity/microsoft.svg",
};

function hidden(name: string, value: string) {
    return <input type="hidden" name={name} value={value} />;
}

export function useSocialProviders() {
    const { data, failureCount } = useQuery({
        queryKey: ["socialProviders"],
        queryFn: ({ signal }) => readSocialProviders(signal),
        initialData: answeredSocialProviders,
        retry: true,
        staleTime: Infinity,
    });
    return {
        providers: data?.providers ?? [],
        passkeyLogin: data?.passkeyLogin ?? false,
        pending: !data && failureCount === 0,
        unread: !data && failureCount > 0,
    };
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
    showDivider = true,
}: {
    process?: "login" | "signup" | "connect";
    showDivider?: boolean;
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
    const callbackUrl =
        typeof window === "undefined"
            ? ""
            : `${window.location.origin}${routes.socialCallback()}`;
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
                    {hidden("csrfmiddlewaretoken", csrfToken)}
                    {hidden("provider", provider)}
                    {hidden("process", flow)}
                    {next && hidden("next", next)}
                    {hidden("callback_url", callbackUrl)}
                    <button className="social-provider" type="submit">
                        <picture>
                            <img
                                src={providerIcon[provider]}
                                alt=""
                                aria-hidden="true"
                                width={20}
                                height={20}
                                decoding="sync"
                            />
                        </picture>
                        <span>{t(`${label}.${provider}`)}</span>
                    </button>
                </form>
            ))}
            {providers.includes("microsoft") && (
                <p className="muted social-provider-hint">
                    {t("microsoftHint")}
                </p>
            )}
            {flow === "login" && showDivider && (
                <div className="auth-divider">
                    <span>{t("emailDivider")}</span>
                </div>
            )}
        </div>
    );
}
