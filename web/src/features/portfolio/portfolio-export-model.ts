import { firstShownDay } from "@/features/forecast/date-bounds";
import { apiUrl } from "@/lib/api/client";
import { ApiError, errorFromResponse } from "@/lib/api/errors";
import { prepared, sendDownload } from "@/lib/api/lane";
import { trackWrite } from "@/lib/api/writes";
import type { AuthResult } from "@/lib/auth-api";
import { XLSX } from "@/lib/export-file";
import { plantDay, shiftDay } from "@/lib/format/time";
import { saveFile } from "@/lib/save-file";
import type { components } from "@/lib/schema";
import { loadSession } from "@/lib/session-client";

const MARKET_ZONE = "Europe/Istanbul";
export const FEED_BASIC_USERNAME = "pyracast";
export const MAX_TOKEN_NAME_LENGTH = 80;
export const MAX_ACTIVE_TOKENS = 10;

const MAX_OFFSET_DAYS = 2;
const CSV_MIME = "text/csv";
const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;

export type FeedToken = components["schemas"]["FeedTokenOutput"];
export type FeedTokenSecret = components["schemas"]["FeedTokenSecretOutput"];
export type PortfolioFormat = "xlsx" | "csv";
export type TokenStatus = "active" | "expired" | "revoked";

export type DateBounds = {
    today: string;
    tomorrow: string;
    min: string;
    max: string;
};

export type SecretDialogState = {
    mode: "minted" | "rotated";
    name: string;
    expiresAt: string;
    secret: string;
};

export type ConfirmDialogState = {
    kind: "rotate" | "revoke";
    token: FeedToken;
};

export function portfolioDateBounds(now: Date = new Date()): DateBounds {
    const today = plantDay(MARKET_ZONE, 0, now);
    return {
        today,
        tomorrow: shiftDay(today, 1),
        min: firstShownDay(today),
        max: shiftDay(today, MAX_OFFSET_DAYS),
    };
}

export function isValidPortfolioDate(
    value: string,
    bounds: DateBounds,
): boolean {
    return ISO_DAY.test(value) && value >= bounds.min && value <= bounds.max;
}

export function normalizeTokenName(raw: string): string {
    return raw.trim().replace(/\s+/gu, " ");
}

export function tokenStatus(token: FeedToken, nowMs: number): TokenStatus {
    if (token.revoked_at !== null) return "revoked";
    const expiresMs = Date.parse(token.expires_at);
    return Number.isFinite(expiresMs) && expiresMs <= nowMs
        ? "expired"
        : "active";
}

export function hasDuplicateActiveName(
    tokens: readonly FeedToken[],
    rawName: string,
    nowMs: number,
): boolean {
    const candidate = normalizeTokenName(rawName).toLowerCase();
    if (!candidate) return false;
    return tokens.some(
        (token) =>
            tokenStatus(token, nowMs) === "active" &&
            normalizeTokenName(token.name).toLowerCase() === candidate,
    );
}

// Keep only non-secret token metadata so secrets never enter query caches or lists.
export function stripSecret(output: FeedTokenSecret): FeedToken {
    return {
        id: output.id,
        name: output.name,
        generation: output.generation,
        created_at: output.created_at,
        rotated_at: output.rotated_at,
        expires_at: output.expires_at,
        last_used_at: output.last_used_at,
        revoked_at: output.revoked_at,
    };
}

export function feedUrl(
    origin: string,
    tenantId: number,
    format: PortfolioFormat,
): string {
    const path =
        format === "csv"
            ? apiUrl("/api/feeds/{tenant_id}/portfolio.csv", {
                  path: { tenant_id: tenantId },
              })
            : apiUrl("/api/feeds/{tenant_id}/portfolio.xlsx", {
                  path: { tenant_id: tenantId },
              });
    return `${origin}${path}`;
}

function parseAttachmentFilename(
    disposition: string | null,
    fallback: string,
    format: PortfolioFormat,
): string {
    if (!disposition) return fallback;
    const ext = format === "xlsx" ? "\\.xlsx" : "\\.csv";
    const utf8Match = new RegExp(
        `(?:^|;)\\s*filename\\*=UTF-8''([^;\\r\\n]+${ext})(?=\\s*(?:;|$))`,
        "i",
    ).exec(disposition);
    if (utf8Match?.[1]) {
        try {
            const decoded = decodeURIComponent(utf8Match[1]).replace(
                /[/\\]/g,
                "-",
            );
            if (decoded) return decoded;
        } catch {
            // Fall through to plain filename header.
        }
    }
    const plainMatch = new RegExp(
        `(?:^|;)\\s*filename=("?)([a-z0-9_.-]+${ext})\\1(?=\\s*(?:;|$))`,
        "i",
    ).exec(disposition);
    return plainMatch?.[2] ?? fallback;
}

export async function downloadPortfolioFile(
    tenantId: number,
    date: string,
    format: PortfolioFormat,
    language: string,
): Promise<void> {
    const url =
        format === "xlsx"
            ? apiUrl("/api/tenants/{tenant_id}/portfolio.xlsx", {
                  path: { tenant_id: tenantId },
                  query: { date },
              })
            : apiUrl("/api/tenants/{tenant_id}/portfolio.csv", {
                  path: { tenant_id: tenantId },
                  query: { date },
              });
    const mime = format === "xlsx" ? XLSX : CSV_MIME;
    const fallback = `pyracast-w${tenantId}-${date}-portfolio.${format}`;
    const { blob, disposition } = await sendDownload(url, mime, language);
    saveFile(blob, parseAttachmentFilename(disposition, fallback, format));
}

function isStepUpResponse(
    status: number,
    data: unknown,
): data is AuthResult<unknown> {
    if (
        status !== 401 ||
        !data ||
        typeof data !== "object" ||
        Array.isArray(data)
    )
        return false;
    const record = data as Record<string, unknown>;
    const meta = record.meta;
    return (
        record.status === 401 &&
        typeof meta === "object" &&
        meta !== null &&
        typeof (meta as Record<string, unknown>).is_authenticated === "boolean"
    );
}

export type TokenWriteOutcome<T> =
    { kind: "ok"; data: T } | { kind: "step_up"; result: AuthResult<unknown> };

export async function feedTokenWrite<T>(request: {
    method: "POST" | "DELETE";
    url: string;
    body?: unknown;
}): Promise<TokenWriteOutcome<T>> {
    const answer = await trackWrite(prepared(request));
    if (answer.ok) return { kind: "ok", data: answer.data as T };
    if (isStepUpResponse(answer.status, answer.data)) {
        return {
            kind: "step_up",
            result: { ...answer.data, status: answer.status },
        };
    }
    const error = errorFromResponse(answer.status, answer.data);
    if (error.code === "not_authenticated" || error.code === "session_ended") {
        await loadSession().catch(() => {});
    }
    if (
        error.status === 429 &&
        error.retryAfter === null &&
        answer.retryAfter
    ) {
        const parsed = Number.parseInt(answer.retryAfter, 10);
        if (Number.isInteger(parsed) && parsed >= 0) {
            throw new ApiError(error.message, {
                status: error.status,
                code: error.code,
                fields: error.fields,
                retryAfter: parsed,
                requestId: error.requestId,
                body: error.body,
            });
        }
    }
    throw error;
}

export function retryAfterSeconds(error: unknown): number | null {
    if (error instanceof ApiError && error.status === 429) {
        return error.retryAfter;
    }
    return null;
}

export async function copyToClipboard(text: string): Promise<boolean> {
    if (
        !text ||
        typeof navigator === "undefined" ||
        !navigator.clipboard?.writeText
    ) {
        return false;
    }
    try {
        await navigator.clipboard.writeText(text);
        return true;
    } catch {
        return false;
    }
}
