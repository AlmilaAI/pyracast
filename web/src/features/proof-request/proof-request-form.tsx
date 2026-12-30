"use client";

import { useRef, useState, useSyncExternalStore, type FormEvent } from "react";
import type { Language } from "@/i18n/language";
import { checkEic, normalizeEic } from "@/lib/eic";
import { formatDay } from "@/lib/format/time";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { publicPath } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import {
    formatRetryWait,
    proofRequestCopy,
    type ProofRequestCopy,
    type RequesterRole,
} from "./proof-request-copy";
import styles from "./proof-request.module.css";

type ProofRequestCreateInput = components["schemas"]["ProofRequestCreateInput"];
type IdentifierMode = "province" | "eic";
type FieldKey =
    | "plant_name"
    | "province"
    | "plant_eic"
    | "email"
    | "role"
    | "kvkk_acknowledged";
type FieldErrors = Partial<Record<FieldKey, string>>;

const REQUEST_TIMEOUT_MS = 15_000;
const NOTICE_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const FIELD_ORDER: readonly FieldKey[] = [
    "plant_name",
    "province",
    "plant_eic",
    "email",
    "role",
    "kvkk_acknowledged",
];
const EMAIL_SHAPE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

function parseRetryAfter(
    response: Response,
    body: Record<string, unknown> | null,
): number | null {
    const bodySeconds = body?.retry_after;
    if (typeof bodySeconds === "number" && Number.isFinite(bodySeconds)) {
        return bodySeconds > 0 ? bodySeconds : null;
    }
    const header = response.headers.get("retry-after");
    if (!header) return null;
    const trimmed = header.trim();
    if (/^\d+$/.test(trimmed)) {
        const parsed = Number.parseInt(trimmed, 10);
        return parsed > 0 ? parsed : null;
    }
    const at = Date.parse(trimmed);
    if (!Number.isNaN(at)) {
        const delta = Math.ceil((at - Date.now()) / 1000);
        return delta > 0 ? delta : null;
    }
    return null;
}

function asRecord(value: unknown): Record<string, unknown> | null {
    return typeof value === "object" && value !== null && !Array.isArray(value)
        ? (value as Record<string, unknown>)
        : null;
}

function validateForm(
    values: {
        plantName: string;
        mode: IdentifierMode;
        province: string;
        plantEic: string;
        email: string;
        role: RequesterRole | "";
        acknowledged: boolean;
    },
    copy: ProofRequestCopy,
): { errors: FieldErrors; normalizedEic: string } {
    const errors: FieldErrors = {};
    const name = values.plantName.trim().replace(/\s+/g, " ");
    if (name.length < 2) errors.plant_name = copy.validation.plantName;

    let normalizedEic = "";
    if (values.mode === "eic") {
        normalizedEic = normalizeEic(values.plantEic);
        if (!normalizedEic) {
            errors.plant_eic = copy.validation.eicRequired;
        } else {
            const checked = checkEic(normalizedEic);
            if (checked.kind === "refused") {
                errors.plant_eic = copy.validation.eic[checked.reason];
            } else {
                normalizedEic = checked.code;
            }
        }
    } else {
        const province = values.province.trim().replace(/\s+/g, " ");
        if (province.length < 2) errors.province = copy.validation.province;
    }

    const email = values.email.trim();
    if (!EMAIL_SHAPE.test(email)) errors.email = copy.validation.email;
    if (!values.role) errors.role = copy.validation.role;
    if (!values.acknowledged) errors.kvkk_acknowledged = copy.validation.kvkk;

    return { errors, normalizedEic };
}

function mapServerFields(
    rawFields: unknown,
    mode: IdentifierMode,
): {
    fields: FieldErrors;
    staleNotice: boolean;
    switchedMode?: IdentifierMode;
} {
    const record = asRecord(rawFields);
    if (!record) return { fields: {}, staleNotice: false };
    const fields: FieldErrors = {};
    let staleNotice = false;
    let switchedMode: IdentifierMode | undefined;
    for (const [key, value] of Object.entries(record)) {
        if (typeof value !== "string" || !value.trim()) continue;
        if (key === "kvkk_notice_version") {
            staleNotice = true;
            continue;
        }
        if (
            key === "plant_name" ||
            key === "province" ||
            key === "plant_eic" ||
            key === "email" ||
            key === "role" ||
            key === "kvkk_acknowledged"
        ) {
            fields[key] = value;
            if (key === "plant_eic" && mode !== "eic") switchedMode = "eic";
            if (key === "province" && mode !== "province")
                switchedMode = "province";
        }
    }
    return { fields, staleNotice, switchedMode };
}

type SubmitOutcome =
    | { kind: "received"; message: string }
    | {
          kind: "error";
          banner: string;
          fields?: FieldErrors;
          staleNotice?: boolean;
          switchedMode?: IdentifierMode;
      };

async function submitRequest(
    payload: ProofRequestCreateInput,
    language: Language,
    mode: IdentifierMode,
    copy: ProofRequestCopy,
): Promise<SubmitOutcome> {
    if (navigator.onLine === false) {
        return { kind: "error", banner: copy.errors.offline };
    }
    const controller = new AbortController();
    const timer = window.setTimeout(
        () => controller.abort(),
        REQUEST_TIMEOUT_MS,
    );
    try {
        const response = await fetch("/api/proof-requests/", {
            method: "POST",
            credentials: "omit",
            cache: "no-store",
            referrerPolicy: "no-referrer",
            redirect: "error",
            signal: controller.signal,
            headers: {
                "Content-Type": "application/json",
                Accept: "application/json",
                "Accept-Language": language,
            },
            body: JSON.stringify(payload),
        });
        let rawBody: unknown = null;
        try {
            rawBody = await response.json();
        } catch (parseError) {
            if (
                controller.signal.aborted ||
                !(parseError instanceof SyntaxError)
            ) {
                throw parseError;
            }
            rawBody = null;
        }
        const body = asRecord(rawBody);
        if (response.status === 202) {
            const status = body?.status;
            const message = body?.message;
            if (
                status === "received" &&
                typeof message === "string" &&
                message.trim().length > 0
            ) {
                return { kind: "received", message: message.trim() };
            }
            return { kind: "error", banner: copy.errors.malformedReply };
        }
        if (response.status === 400) {
            const mapped = mapServerFields(body?.fields, mode);
            if (mapped.staleNotice) {
                return {
                    kind: "error",
                    banner: copy.errors.staleNotice,
                    fields: mapped.fields,
                    staleNotice: true,
                    switchedMode: mapped.switchedMode,
                };
            }
            if (Object.keys(mapped.fields).length > 0) {
                return {
                    kind: "error",
                    banner: copy.errors.checkFields,
                    fields: mapped.fields,
                    switchedMode: mapped.switchedMode,
                };
            }
            const serverMessage =
                typeof body?.message === "string" && body.message.trim()
                    ? body.message.trim()
                    : copy.errors.checkFields;
            return { kind: "error", banner: serverMessage };
        }
        if (response.status === 403) {
            return { kind: "error", banner: copy.errors.forbidden };
        }
        if (response.status === 429) {
            const seconds = parseRetryAfter(response, body);
            const banner =
                seconds !== null
                    ? copy.errors.throttledWithWait(
                          formatRetryWait(language, seconds),
                      )
                    : copy.errors.throttledGeneric;
            return { kind: "error", banner };
        }
        if (response.status >= 500) {
            return { kind: "error", banner: copy.errors.serverError };
        }
        return { kind: "error", banner: copy.errors.malformedReply };
    } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") {
            return { kind: "error", banner: copy.errors.timeout };
        }
        return { kind: "error", banner: copy.errors.offline };
    } finally {
        window.clearTimeout(timer);
    }
}

async function fetchCurrentNoticeVersion(
    language: Language,
): Promise<string | null> {
    if (navigator.onLine === false) {
        return null;
    }
    const controller = new AbortController();
    const timer = window.setTimeout(
        () => controller.abort(),
        REQUEST_TIMEOUT_MS,
    );
    try {
        const response = await fetch(proofRequestPath(language), {
            method: "GET",
            credentials: "omit",
            cache: "no-store",
            referrerPolicy: "no-referrer",
            redirect: "error",
            signal: controller.signal,
            headers: {
                Accept: "text/html",
                "Accept-Language": language,
            },
        });
        if (!response.ok) return null;
        const html = await response.text();
        const doc = new DOMParser().parseFromString(html, "text/html");
        const found = doc
            .querySelector("[data-proof-notice-version]")
            ?.getAttribute("data-proof-notice-version")
            ?.trim();
        return found && NOTICE_DATE_RE.test(found) ? found : null;
    } catch {
        return null;
    } finally {
        window.clearTimeout(timer);
    }
}

const subscribeNoop = () => () => {};
const getClientHydrated = () => true;
const getServerHydrated = () => false;

export function ProofRequestForm({
    language,
    noticeVersion,
}: {
    language: Language;
    noticeVersion: string;
}) {
    const copy = proofRequestCopy[language];
    const hydrated = useSyncExternalStore(
        subscribeNoop,
        getClientHydrated,
        getServerHydrated,
    );
    const [plantName, setPlantName] = useState("");
    const [mode, setMode] = useState<IdentifierMode>("province");
    const [province, setProvince] = useState("");
    const [plantEic, setPlantEic] = useState("");
    const [email, setEmail] = useState("");
    const [role, setRole] = useState<RequesterRole | "">("");
    const [acknowledged, setAcknowledged] = useState(false);
    const [activeNoticeVersion, setActiveNoticeVersion] =
        useState(noticeVersion);
    const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
    const [banner, setBanner] = useState<string | null>(null);
    const [noticeInfo, setNoticeInfo] = useState<string | null>(null);
    const [staleNotice, setStaleNotice] = useState(false);
    const [refreshingNotice, setRefreshingNotice] = useState(false);
    const [submitting, setSubmitting] = useState(false);
    const [receipt, setReceipt] = useState<string | null>(null);

    const inFlightRef = useRef(false);
    const bannerRef = useRef<HTMLDivElement>(null);
    const receiptRef = useRef<HTMLDivElement>(null);
    const plantNameRef = useRef<HTMLInputElement>(null);
    const provinceRef = useRef<HTMLInputElement>(null);
    const plantEicRef = useRef<HTMLInputElement>(null);
    const emailRef = useRef<HTMLInputElement>(null);
    const roleRef = useRef<HTMLSelectElement>(null);
    const acknowledgedRef = useRef<HTMLInputElement>(null);

    function focusFirstError(errors: FieldErrors) {
        const refMap: Record<FieldKey, HTMLElement | null> = {
            plant_name: plantNameRef.current,
            province: provinceRef.current,
            plant_eic: plantEicRef.current,
            email: emailRef.current,
            role: roleRef.current,
            kvkk_acknowledged: acknowledgedRef.current,
        };
        for (const key of FIELD_ORDER) {
            if (errors[key] && refMap[key]) {
                refMap[key]?.focus();
                return;
            }
        }
        bannerRef.current?.focus();
    }

    function clearFieldError(field: FieldKey) {
        setFieldErrors((current) => {
            if (!current[field]) return current;
            const next = { ...current };
            delete next[field];
            return next;
        });
    }

    async function handleRefreshNotice() {
        if (inFlightRef.current || refreshingNotice) return;
        setRefreshingNotice(true);
        setNoticeInfo(null);
        try {
            const latest = await fetchCurrentNoticeVersion(language);
            if (!latest) {
                setBanner(copy.errors.noticeRefreshFailed);
                window.requestAnimationFrame(() => bannerRef.current?.focus());
                return;
            }
            setActiveNoticeVersion(latest);
            setAcknowledged(false);
            setStaleNotice(false);
            setBanner(null);
            clearFieldError("kvkk_acknowledged");
            setNoticeInfo(copy.noticeRefreshedMessage);
            window.requestAnimationFrame(() =>
                acknowledgedRef.current?.focus(),
            );
        } finally {
            setRefreshingNotice(false);
        }
    }

    async function handleSubmit(event: FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (inFlightRef.current || refreshingNotice) return;

        const { errors, normalizedEic } = validateForm(
            {
                plantName,
                mode,
                province,
                plantEic,
                email,
                role,
                acknowledged,
            },
            copy,
        );
        if (Object.keys(errors).length > 0) {
            setFieldErrors(errors);
            setBanner(copy.errors.checkFields);
            setNoticeInfo(null);
            setStaleNotice(false);
            window.requestAnimationFrame(() => focusFirstError(errors));
            return;
        }

        inFlightRef.current = true;
        setSubmitting(true);
        setFieldErrors({});
        setBanner(null);
        setNoticeInfo(null);
        setStaleNotice(false);

        const payload: ProofRequestCreateInput = {
            plant_name: plantName.trim().replace(/\s+/g, " "),
            ...(mode === "eic"
                ? { plant_eic: normalizedEic, province: "" }
                : {
                      plant_eic: "",
                      province: province.trim().replace(/\s+/g, " "),
                  }),
            email: email.trim(),
            role: role as RequesterRole,
            language,
            kvkk_acknowledged: true,
            kvkk_notice_version: activeNoticeVersion,
        };

        try {
            const outcome = await submitRequest(payload, language, mode, copy);
            if (outcome.kind === "received") {
                setReceipt(outcome.message);
                window.requestAnimationFrame(() => receiptRef.current?.focus());
                return;
            }
            if (outcome.switchedMode) setMode(outcome.switchedMode);
            const nextErrors = outcome.fields ?? {};
            setFieldErrors(nextErrors);
            setBanner(outcome.banner);
            setStaleNotice(Boolean(outcome.staleNotice));
            window.requestAnimationFrame(() => {
                if (outcome.staleNotice) {
                    bannerRef.current?.focus();
                } else {
                    focusFirstError(nextErrors);
                }
            });
        } finally {
            inFlightRef.current = false;
            setSubmitting(false);
        }
    }

    if (receipt !== null) {
        return (
            <div
                ref={receiptRef}
                tabIndex={-1}
                className={styles.receipt}
                role="status"
                aria-live="polite"
            >
                <h2>{copy.receivedTitle}</h2>
                <p>{receipt}</p>
                <a href={publicPath(language, "home")}>{copy.backHome}</a>
            </div>
        );
    }

    const privacyHref = publicPath(language, "privacy");
    const noticeDateLabel = formatDay(language, activeNoticeVersion);
    const busy = submitting || refreshingNotice;

    return (
        <form
            method="post"
            noValidate
            className={styles.form}
            onSubmit={(event) => {
                void handleSubmit(event);
            }}
        >
            {banner && (
                <div
                    ref={bannerRef}
                    tabIndex={-1}
                    role="alert"
                    className={styles.alert}
                >
                    <p>{banner}</p>
                    {staleNotice && (
                        <p className={styles.alertAction}>
                            <button
                                type="button"
                                className={styles.alertButton}
                                disabled={busy}
                                onClick={() => {
                                    void handleRefreshNotice();
                                }}
                            >
                                {refreshingNotice
                                    ? copy.refreshingNoticeLabel
                                    : copy.refreshNoticeLabel}
                            </button>
                        </p>
                    )}
                </div>
            )}
            {noticeInfo && (
                <div
                    role="status"
                    aria-live="polite"
                    className={styles.noticeInfo}
                >
                    <p>{noticeInfo}</p>
                </div>
            )}

            <fieldset className={styles.controlsFieldset} disabled={busy}>
                <div className={styles.field}>
                    <label className={styles.label} htmlFor="proof-plant-name">
                        {copy.plantNameLabel}
                    </label>
                    <input
                        ref={plantNameRef}
                        id="proof-plant-name"
                        type="text"
                        required
                        minLength={2}
                        maxLength={200}
                        value={plantName}
                        onChange={(event) => {
                            setPlantName(event.target.value);
                            clearFieldError("plant_name");
                        }}
                        className={styles.input}
                        aria-invalid={Boolean(fieldErrors.plant_name)}
                        aria-describedby={
                            fieldErrors.plant_name
                                ? "proof-plant-name-hint proof-plant-name-error"
                                : "proof-plant-name-hint"
                        }
                    />
                    <span id="proof-plant-name-hint" className={styles.hint}>
                        {copy.plantNameHint}
                    </span>
                    {fieldErrors.plant_name && (
                        <span
                            id="proof-plant-name-error"
                            className={styles.fieldError}
                        >
                            {fieldErrors.plant_name}
                        </span>
                    )}
                </div>

                <fieldset className={styles.fieldset}>
                    <legend className={styles.legend}>
                        {copy.identifierLegend}
                    </legend>
                    <div className={styles.modes}>
                        <label
                            className={`${styles.modeOption} ${mode === "province" ? styles.modeOptionActive : ""}`}
                        >
                            <input
                                type="radio"
                                name="identifier_mode"
                                value="province"
                                checked={mode === "province"}
                                onChange={() => {
                                    setMode("province");
                                    clearFieldError("plant_eic");
                                }}
                            />
                            <span>{copy.modeProvince}</span>
                        </label>
                        <label
                            className={`${styles.modeOption} ${mode === "eic" ? styles.modeOptionActive : ""}`}
                        >
                            <input
                                type="radio"
                                name="identifier_mode"
                                value="eic"
                                checked={mode === "eic"}
                                onChange={() => {
                                    setMode("eic");
                                    clearFieldError("province");
                                }}
                            />
                            <span>{copy.modeEic}</span>
                        </label>
                    </div>

                    {mode === "province" ? (
                        <div className={styles.field}>
                            <label
                                className={styles.label}
                                htmlFor="proof-province"
                            >
                                {copy.provinceLabel}
                            </label>
                            <input
                                ref={provinceRef}
                                id="proof-province"
                                type="text"
                                required
                                minLength={2}
                                maxLength={80}
                                value={province}
                                onChange={(event) => {
                                    setProvince(event.target.value);
                                    clearFieldError("province");
                                }}
                                className={styles.input}
                                aria-invalid={Boolean(fieldErrors.province)}
                                aria-describedby={
                                    fieldErrors.province
                                        ? "proof-province-error"
                                        : undefined
                                }
                            />
                            {fieldErrors.province && (
                                <span
                                    id="proof-province-error"
                                    className={styles.fieldError}
                                >
                                    {fieldErrors.province}
                                </span>
                            )}
                        </div>
                    ) : (
                        <div className={styles.field}>
                            <label
                                className={styles.label}
                                htmlFor="proof-plant-eic"
                            >
                                {copy.eicLabel}
                            </label>
                            <input
                                ref={plantEicRef}
                                id="proof-plant-eic"
                                type="text"
                                required
                                maxLength={32}
                                autoCapitalize="characters"
                                autoCorrect="off"
                                spellCheck={false}
                                value={plantEic}
                                onChange={(event) => {
                                    setPlantEic(event.target.value);
                                    clearFieldError("plant_eic");
                                }}
                                className={styles.input}
                                aria-invalid={Boolean(fieldErrors.plant_eic)}
                                aria-describedby={
                                    fieldErrors.plant_eic
                                        ? "proof-eic-hint proof-eic-error"
                                        : "proof-eic-hint"
                                }
                            />
                            <span id="proof-eic-hint" className={styles.hint}>
                                {copy.eicHint}
                            </span>
                            {fieldErrors.plant_eic && (
                                <span
                                    id="proof-eic-error"
                                    className={styles.fieldError}
                                >
                                    {fieldErrors.plant_eic}
                                </span>
                            )}
                        </div>
                    )}
                </fieldset>

                <div className={styles.field}>
                    <label className={styles.label} htmlFor="proof-email">
                        {copy.emailLabel}
                    </label>
                    <input
                        ref={emailRef}
                        id="proof-email"
                        type="email"
                        required
                        maxLength={254}
                        autoComplete="email"
                        value={email}
                        onChange={(event) => {
                            setEmail(event.target.value);
                            clearFieldError("email");
                        }}
                        className={styles.input}
                        aria-invalid={Boolean(fieldErrors.email)}
                        aria-describedby={
                            fieldErrors.email ? "proof-email-error" : undefined
                        }
                    />
                    {fieldErrors.email && (
                        <span
                            id="proof-email-error"
                            className={styles.fieldError}
                        >
                            {fieldErrors.email}
                        </span>
                    )}
                </div>

                <div className={styles.field}>
                    <label className={styles.label} htmlFor="proof-role">
                        {copy.roleLabel}
                    </label>
                    <select
                        ref={roleRef}
                        id="proof-role"
                        required
                        value={role}
                        onChange={(event) => {
                            setRole(event.target.value as RequesterRole | "");
                            clearFieldError("role");
                        }}
                        className={styles.select}
                        aria-invalid={Boolean(fieldErrors.role)}
                        aria-describedby={
                            fieldErrors.role ? "proof-role-error" : undefined
                        }
                    >
                        <option value="">{copy.rolePlaceholder}</option>
                        {copy.roles.map((option) => (
                            <option key={option.value} value={option.value}>
                                {option.label}
                            </option>
                        ))}
                    </select>
                    {fieldErrors.role && (
                        <span
                            id="proof-role-error"
                            className={styles.fieldError}
                        >
                            {fieldErrors.role}
                        </span>
                    )}
                </div>

                <div className={styles.field}>
                    <div
                        className={`${styles.checkboxRow} ${fieldErrors.kvkk_acknowledged ? styles.checkboxRowError : ""}`}
                    >
                        <input
                            ref={acknowledgedRef}
                            id="proof-kvkk"
                            type="checkbox"
                            required
                            checked={acknowledged}
                            onChange={(event) => {
                                setAcknowledged(event.target.checked);
                                clearFieldError("kvkk_acknowledged");
                            }}
                            className={styles.checkbox}
                            aria-invalid={Boolean(
                                fieldErrors.kvkk_acknowledged,
                            )}
                            aria-describedby={
                                fieldErrors.kvkk_acknowledged
                                    ? "proof-kvkk-meta proof-kvkk-error"
                                    : "proof-kvkk-meta"
                            }
                        />
                        <label
                            className={styles.checkboxLabel}
                            htmlFor="proof-kvkk"
                        >
                            {copy.noticeBeforeLink}
                            <a
                                href={privacyHref}
                                target="_blank"
                                rel="noopener noreferrer"
                            >
                                {copy.noticeLinkLabel}
                                <span className={styles.srOnly}>
                                    {" "}
                                    {copy.noticeNewTabHint}
                                </span>
                            </a>
                            {copy.noticeAfterLink}
                            <span
                                id="proof-kvkk-meta"
                                className={styles.noticeMeta}
                            >
                                {copy.noticeVersionPrefix}:{" "}
                                <time
                                    dateTime={activeNoticeVersion}
                                    data-proof-notice-version={
                                        activeNoticeVersion
                                    }
                                >
                                    {noticeDateLabel}
                                </time>
                            </span>
                        </label>
                    </div>
                    {fieldErrors.kvkk_acknowledged && (
                        <span
                            id="proof-kvkk-error"
                            className={styles.fieldError}
                        >
                            {fieldErrors.kvkk_acknowledged}
                        </span>
                    )}
                </div>
            </fieldset>

            <button
                type="submit"
                className={styles.submit}
                disabled={busy || !hydrated}
                aria-busy={submitting}
            >
                {submitting ? copy.submittingLabel : copy.submitLabel}
            </button>
        </form>
    );
}
