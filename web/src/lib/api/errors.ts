import type { components } from "../schema";
import { browserErrors } from "@/i18n/browser";

export type ErrorCode = components["schemas"]["ErrorCode"];
export type ErrorBody = components["schemas"]["Error"];

type ErrorDetails = {
    status: number;
    code: ErrorCode | null;
    fields: Record<string, string>;
    retryAfter: number | null;
    requestId: string | null;
    body: unknown;
};

// The only errors whose message is shown as written; any other failure is shown as a localized generic message.
export class DisplayError extends Error {}

export class ApiError extends DisplayError {
    readonly status: number;
    readonly code: ErrorCode | null;
    readonly fields: Record<string, string>;
    readonly retryAfter: number | null;
    readonly requestId: string | null;
    // The whole contract body, for a refusal that carries more than its code.
    readonly body: unknown;

    constructor(message: string, details: Partial<ErrorDetails> = {}) {
        super(message);
        this.status = details.status ?? 0;
        this.code = details.code ?? null;
        this.fields = details.fields ?? {};
        this.retryAfter = details.retryAfter ?? null;
        this.requestId = details.requestId ?? null;
        this.body = details.body ?? null;
    }
}

// Status 0 like a lost connection, but this tab refused the request before it left.
export class NotSentError extends ApiError {}

export class NetworkError extends ApiError {}

// A refusal the person lifts without leaving the screen, so the same save can follow and its input stays.
export function liftedInPlace(error: unknown) {
    return error instanceof ApiError && error.code === "support_read_only";
}

export class UnconfirmedError extends ApiError {}

export function answerLost(error: unknown): boolean {
    return error instanceof UnconfirmedError;
}

// A POST that changes nothing, such as a preview, failed as a read would when its answer was lost.
export function readFailure(error: unknown) {
    if (!(error instanceof UnconfirmedError)) return error;
    const { status } = error;
    const t = browserErrors();
    const message =
        status === 0
            ? t("network")
            : status < 300
              ? t("invalidResponse")
              : t("request", { status });
    return new ApiError(message, { status });
}

type SplitCodes<
    S extends string,
    Acc extends string = never,
> = S extends `${infer Head},${infer Tail}`
    ? SplitCodes<Tail, Acc | Head>
    : Acc | S;

function exactErrorCodeSet<S extends string>(
    codes: Exclude<ErrorCode, SplitCodes<S>> extends never
        ? Exclude<SplitCodes<S>, ErrorCode> extends never
            ? S
            : never
        : never,
): ReadonlySet<string> {
    return new Set(codes.split(","));
}

// The compiler keeps this set equal to the generated vocabulary.
const ERROR_CODES = exactErrorCodeSet(
    "invalid_request,bad_request,session_ended,session_changed,support_ended,support_read_only,passkey_required,not_authenticated,csrf_failed,permission_denied,invalid_proxy_headers,membership_required,workspace_admin_required,admin_edits_directly,platform_admin_required,invitation_email_unverified,not_found,method_not_allowed,not_acceptable,unsupported_media_type,conflict,throttled,session_busy,invitation_rate_limited,server_error,busy,database_conflict,request_timeout,maintenance,request_too_large,configuration_unavailable,location_already_has_plant,plant_submission_required,location_unchanged,location_already_exists,calculation_out_of_range,trash_retention_expired,date_out_of_range,incident_closed,incident_overlap,incident_starts_in_future,incident_ends_before_start,incident_ends_in_future,incident_capacity_exceeded,invitation_unavailable,platform_account_cannot_join,invitation_member_exists,workspace_admin_not_removable,member_unavailable,region_revision_changed,location_change_already_pending,location_change_already_reviewed,incident_revision_changed,outage_update_confirmation_required,outage_candidate_changed,outage_candidate_unrelated,idempotency_key_reused,pending_request_limit,production_implausible,production_import_in_progress,production_import_waiting_limit,production_import_stale_review,unsupported_import_format,import_file_too_large,production_revision_changed,production_partial_hour_coverage,filed_plan_conflict,production_plan_conflict,request_already_closed,request_conflict,review_context_changed,workspace_admin_changed,recipient_required,duplicate_recipients,recipient_limit_exceeded,reminder_schedule_changed,reminder_disclosure_changed,plant_not_approved,configuration_changed,review_reason_required,plant_parameters_changed,plant_code_changed,capacity_entry_changed,regime_entry_changed,plant_edit_blocked,unapproved_workspace_limit,feed_token_limit_reached,feed_token_revoked,feed_token_changed,feed_auth_invalid,feed_token_in_url,proof_unavailable",
);

export function displayMessage(error: unknown, fallback: string): string {
    return error instanceof DisplayError && error.message
        ? error.message
        : fallback;
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return !!value && typeof value === "object" && !Array.isArray(value);
}

function errorCode(value: unknown): ErrorCode | null {
    return typeof value === "string" && ERROR_CODES.has(value)
        ? (value as ErrorCode)
        : null;
}

function fieldMessages(value: unknown): Record<string, string> {
    if (!isRecord(value)) return {};
    return Object.fromEntries(
        Object.entries(value).filter(
            (entry): entry is [string, string] => typeof entry[1] === "string",
        ),
    );
}

function seconds(value: unknown): number | null {
    return Number.isInteger(value) && (value as number) >= 0
        ? (value as number)
        : null;
}

type ContractBody = Record<string, unknown> & {
    code: string;
    message: string;
};

export function isContractBody(data: unknown): data is ContractBody {
    return (
        isRecord(data) &&
        typeof data.code === "string" &&
        typeof data.message === "string"
    );
}

export function errorFromResponse(status: number, data: unknown): ApiError {
    const t = browserErrors();
    if (!isContractBody(data))
        return new ApiError(t("request", { status }), { status });
    const requestId =
        typeof data.request_id === "string" ? data.request_id : null;
    return new ApiError(
        requestId
            ? `${data.message} ${t("reference", { reference: requestId })}`
            : data.message,
        {
            status,
            code: errorCode(data.code),
            fields: fieldMessages(data.fields),
            retryAfter: seconds(data.retry_after),
            requestId,
            body: data,
        },
    );
}
