import type { AuthResult } from "@/lib/auth-api";

export type Mode =
    | "login"
    | "register"
    | "verify"
    | "mfa"
    | "forgot"
    | "reset"
    | "socialSignup";
export type PendingMode = Extract<
    Mode,
    "verify" | "mfa" | "reset" | "socialSignup"
>;
export type AuthMessage =
    "" | "resetDone" | "verified" | "codeRequested" | "passwordChanged";
// A stage the server no longer holds (409) or that the rate limit refuses for now (429).
export type Refusal = "ended" | "limited";

export function isPending(mode: Mode): mode is PendingMode {
    return (
        mode === "verify" ||
        mode === "mfa" ||
        mode === "reset" ||
        mode === "socialSignup"
    );
}

const PENDING_FLOWS: Record<string, Mode> = {
    provider_signup: "socialSignup",
    verify_email: "verify",
    mfa_authenticate: "mfa",
    password_reset_by_code: "reset",
};

export function modeForPendingFlow(result: AuthResult): Mode | undefined {
    const id = result.data?.flows?.find((flow) => flow.is_pending)?.id;
    return id ? PENDING_FLOWS[id] : undefined;
}

const PENDING_KEY = "pyracast.pendingAuth";
let pendingMemory = false;

export function hasPendingAuth() {
    if (pendingMemory) return true;
    try {
        const raw = Number(localStorage.getItem(PENDING_KEY));
        if (raw > 0 && Date.now() - raw < 1_800_000) return true;
        if (raw) localStorage.removeItem(PENDING_KEY);
    } catch {
        // Storage blocked; rely on in-memory flag.
    }
    return false;
}

export function setPendingAuth(pending: boolean) {
    pendingMemory = pending;
    try {
        if (pending) localStorage.setItem(PENDING_KEY, String(Date.now()));
        else localStorage.removeItem(PENDING_KEY);
    } catch {
        return;
    }
}

export function takePasswordChanged() {
    try {
        if (!sessionStorage.getItem("pyracast.passwordChanged")) return false;
        sessionStorage.removeItem("pyracast.passwordChanged");
        return true;
    } catch {
        return false;
    }
}
