import { browserErrors } from "@/i18n/browser";
import {
    ApiError,
    errorFromResponse,
    isContractBody,
    NetworkError,
    UnconfirmedError,
} from "./errors";

export type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
export type LaneRequest = {
    method: Method;
    url: string;
    body?: unknown;
    untilSent?: AbortSignal;
    download?: { mime: string; language: string };
};
type Attachment = { blob: Blob; disposition: string | null };
export type Exchange = {
    status: number;
    ok: boolean;
    data: unknown;
    retryAfter?: string | null;
};
// Only a document opened on a support visit has one, so only its requests can be held back once the visit is left or ended.
type SupportVisit = {
    id: number;
    stopped: () => boolean;
    end: () => void;
    readOnly: (message: string) => void;
};

// Above the 90 s Gunicorn worker timeout and the 10 s the gateway may hold a request during a release, so the
// server answers or fails first.
const TIMEOUT_MS = 105_000;
// session_busy is refused before any view runs, so one retry is safe for every method.
const MAX_RETRY_SECONDS = 2;
const SESSION_READ = "/api/session/";
const TENANT_API = "/api/tenants/";
// Traefik's bad gateway and header timeout and Cloudflare's 520-524 do not say whether a change was applied.
const UPSTREAM_LOST = new Set([502, 504, 520, 521, 522, 523, 524]);
// The gateway also answers with this refusal for a 502 after the upstream ended, when a change may be committed.
const MAINTENANCE = "maintenance";
// Longer than any page takes to open; a screen reached later reads anew.
const EARLY_KEPT_MS = 10_000;

let csrfToken: string | undefined;
let supportVisit: SupportVisit | undefined;
let epoch = 0;
let serial: Promise<unknown> = Promise.resolve();
type Early = {
    tag: string;
    epoch: number;
    sentAt: number;
    answer: Promise<Exchange | undefined>;
};
const early = new Map<string, Early>();
// The tag of the session this tab adopted: "" while signed out, undefined before its first read.
export type Tag = string | undefined;
type SessionCheck = {
    tag: () => Tag;
    shows: (tag: string) => boolean;
    refusal: (request: LaneRequest, tag: string) => ApiError | undefined;
    confirm: () => Promise<Tag>;
};
let session: SessionCheck = {
    tag: () => undefined,
    shows: () => true,
    refusal: () => undefined,
    confirm: () => Promise.resolve(undefined),
};
const unreadable = Symbol("unreadable");

export function setCsrfToken(token: string | undefined) {
    csrfToken = token;
}

export function setSupportVisit(visit: SupportVisit | undefined) {
    supportVisit = visit;
}

export function mutationEpoch() {
    return epoch;
}

export function confirmSessionWith(check: SessionCheck) {
    session = check;
}

export function sessionTag() {
    return session.tag();
}

function unsafe(method: Method) {
    return method !== "GET";
}

function changesSession(url: string) {
    return url.startsWith("/api/session/") || url.startsWith("/api/auth/");
}

export function changedSession() {
    return new ApiError(browserErrors()("sessionChanged"), {
        status: 409,
        code: "session_changed",
    });
}

function refusedAsChanged({ status, data }: Exchange) {
    return (
        status === 409 &&
        (data as { code?: unknown } | null)?.code === "session_changed"
    );
}

function exchange(request: LaneRequest, tag: Tag): Promise<Exchange> {
    if (unsafe(request.method)) epoch++;
    if (!changesSession(request.url)) return attempt(request, tag);
    const result = serial.then(() => attempt(request, tag));
    serial = result.catch(() => {});
    return result;
}

// A read sent before the page knows its session, under the tag this browser last observed. The
// server answers it only while it holds that tag, so it may serve only a page that adopted the tag.
export function askEarly(url: string, tag: string) {
    early.set(url, {
        tag,
        epoch,
        sentAt: Date.now(),
        answer: attempt({ method: "GET", url }, tag).catch(() => undefined),
    });
}

// Taken once, and only where a request sent now would be answered for the same session and state:
// a support visit's requests name the visit.
function earlyAnswer({ method, url, download }: LaneRequest, tag: Tag) {
    const asked = early.get(url);
    if (!asked || method !== "GET" || download) return undefined;
    early.delete(url);
    return asked.tag === tag &&
        asked.epoch === epoch &&
        supportVisit === undefined &&
        Date.now() - asked.sentAt < EARLY_KEPT_MS
        ? asked.answer
        : undefined;
}

// The server refuses a stale tag before any view runs, so one repeat applies nothing twice.
export async function prepared(request: LaneRequest): Promise<Exchange> {
    if (request.url === SESSION_READ) return exchange(request, undefined);
    const tag = sessionTag();
    refuse(request, tag);
    const asked = earlyAnswer(request, tag);
    let answer = asked && (await asked);
    // A refused or failed early read is never shown: the request goes out as if none had.
    if (!answer?.ok) answer = await exchange(request, tag);
    if (refusedAsChanged(answer) && (await confirmed()) === tag)
        answer = await exchange(request, tag);
    if (tag !== undefined && !session.shows(tag)) throw changedSession();
    return answer;
}

function refuse(request: LaneRequest, tag: Tag) {
    const refused =
        tag === undefined ? undefined : session.refusal(request, tag);
    if (refused) throw refused;
}

async function confirmed(): Promise<Tag> {
    return session.confirm().catch(() => undefined);
}

export async function sendWithMeta<T>(
    request: LaneRequest,
): Promise<{ data: T; retryAfter: string | null }> {
    const answer = await prepared(request);
    if (answer.ok)
        return {
            data: answer.data as T,
            retryAfter: answer.retryAfter ?? null,
        };
    const error = errorFromResponse(answer.status, answer.data);
    if (error.code === "support_ended") supportVisit?.end();
    if (error.code === "support_read_only")
        supportVisit?.readOnly(error.message);
    // A session that expired or ended is learnt by a session read; the request is not repeated.
    if (
        !changesSession(request.url) &&
        (error.code === "not_authenticated" || error.code === "session_ended")
    )
        await confirmed();
    throw error;
}

export async function send<T>(request: LaneRequest): Promise<T> {
    return (await sendWithMeta<T>(request)).data;
}

export function sendDownload(url: string, mime: string, language: string) {
    return send<Attachment>({
        method: "GET",
        url,
        download: { mime, language },
    });
}

async function attempt(request: LaneRequest, tag: Tag, retried = false) {
    const result = await deliver(request, tag);
    if (retried || result.ok) return result;
    const error = errorFromResponse(result.status, result.data);
    if (error.code !== "session_busy") return result;
    const seconds = Math.min(error.retryAfter ?? 1, MAX_RETRY_SECONDS);
    await new Promise((resolve) => setTimeout(resolve, seconds * 1000));
    return attempt(request, tag, true);
}

function upstreamLost(response: Response, data: unknown) {
    return isContractBody(data)
        ? data.code === MAINTENANCE &&
              response.headers.get("X-Pyracast-Write") !== "refused"
        : UPSTREAM_LOST.has(response.status);
}

async function deliver(request: LaneRequest, tag: Tag): Promise<Exchange> {
    // A queued or refused attempt can be cancelled. A dispatched write still needs its answer.
    request.untilSent?.throwIfAborted();
    refuse(request, tag);
    const { method, url, body, download } = request;
    const t = browserErrors();
    // Every attempt passes here, a next page and a retry included; the server may hold the visit open again.
    // Thrown rather than answered, so this refusal never ends a visit that is being left.
    if (url.startsWith(TENANT_API) && supportVisit?.stopped())
        throw new ApiError(t("supportEnded"), {
            status: 403,
            code: "support_ended",
        });
    const carriedTag =
        url === SESSION_READ && supportVisit !== undefined ? sessionTag() : tag;
    const init: RequestInit = {
        method,
        credentials: "same-origin",
        cache: "no-store",
        // The API never redirects a request it understood, so a redirect answers nothing that was asked.
        redirect: "error",
        signal: AbortSignal.timeout(TIMEOUT_MS),
        headers: {
            ...(download ? { "Accept-Language": download.language } : {}),
            ...(body === undefined || body instanceof FormData
                ? {}
                : { "Content-Type": "application/json" }),
            ...(csrfToken && (unsafe(method) || url.startsWith("/api/auth/"))
                ? { "X-CSRFToken": csrfToken }
                : {}),
            ...(carriedTag === undefined
                ? {}
                : { "X-Session-Tag": carriedTag }),
            ...(supportVisit === undefined
                ? {}
                : { "X-Support-Visit": String(supportVisit.id) }),
        },
        ...(body === undefined
            ? {}
            : { body: body instanceof FormData ? body : JSON.stringify(body) }),
    };
    let response: Response;
    try {
        response = await fetch(url, init);
    } catch {
        if (unsafe(method)) throw new UnconfirmedError(t("unconfirmed"));
        throw new NetworkError(t("network"));
    }
    const { status, ok } = response;
    if (ok && download) {
        const type = response.headers
            .get("Content-Type")
            ?.split(";")[0]
            ?.trim();
        if (type !== download.mime)
            throw new ApiError(t("invalidResponse"), { status });
        const blob = await response.blob();
        if (!blob.size) throw new ApiError(t("invalidResponse"), { status });
        return {
            status,
            ok,
            data: {
                blob,
                disposition: response.headers.get("Content-Disposition"),
            },
        };
    }
    if (status === 204) return { status, ok, data: null };
    const data: unknown = await response.json().catch(() => unreadable);
    if (unsafe(method) && !ok && upstreamLost(response, data))
        throw new UnconfirmedError(t("unconfirmed"), { status });
    if (data !== unreadable)
        return {
            status,
            ok,
            data,
            retryAfter: response.headers.get("Retry-After"),
        };
    if (!ok) return { status, ok, data: null };
    if (unsafe(method))
        throw new UnconfirmedError(t("unconfirmed"), { status });
    throw new ApiError(t("invalidResponse"), { status });
}
