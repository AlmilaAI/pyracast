import { authUrl } from "./auth-api";

export type SocialProvider = "google" | "microsoft";
export type SignInConfig = {
    providers: SocialProvider[];
    passkeyLogin: boolean;
};
type SignInOptions = {
    data?: {
        socialaccount?: { providers?: { id: string }[] };
        mfa?: { passkey_login_enabled?: boolean };
    };
};
const READ_TIMEOUT_MS = 10_000;

let asked: Promise<SignInConfig> | undefined;
let answered: SignInConfig | undefined;

// Read beside the queue of session requests, so a slow answer never holds a sign-in back. Without
// cookies: a late answer would otherwise restore the CSRF cookie the sign-in replaced.
async function read(signal?: AbortSignal): Promise<SignInConfig> {
    const timeout = AbortSignal.timeout(READ_TIMEOUT_MS);
    const response = await fetch(authUrl("config"), {
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    });
    if (!response.ok)
        throw new Error(`Sign-in options answered ${response.status}.`);
    const { data } = (await response.json()) as SignInOptions;
    const providers = (data?.socialaccount?.providers ?? [])
        .map(({ id }) => id)
        .filter(
            (id): id is SocialProvider => id === "google" || id === "microsoft",
        );
    return {
        providers,
        passkeyLogin: Boolean(data?.mfa?.passkey_login_enabled),
    };
}

// Asked while the page still hydrates, so the buttons are there when the sign-in screen is painted.
export function askSocialProviders() {
    asked = read();
    asked.then(
        (config) => (answered = config),
        () => {},
    );
}

export function answeredSocialProviders() {
    return answered;
}

export function readSocialProviders(signal: AbortSignal) {
    const early = asked;
    asked = undefined;
    return early ?? read(signal);
}
