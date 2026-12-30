"use client";
import { useTranslations } from "next-intl";
import {
    createContext,
    useContext,
    useEffect,
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type ChangeEventHandler,
    type ClipboardEventHandler,
    type FocusEventHandler,
    type FormEventHandler,
    type InputEventHandler,
    type KeyboardEventHandler,
    type MouseEventHandler,
    type ReactNode,
    type Ref,
    type RefObject,
} from "react";
import { ApiError, displayMessage, UnconfirmedError } from "@/lib/api/errors";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import { useDateEcho } from "./date-echo";
import { useAnnounce } from "./live-region";
import { Notice } from "./ui";
import { useCanManageWorkspace } from "./workspace-access";

type Variant = "primary" | "secondary" | "danger";
export type FieldEntry = {
    name: string;
    message: string;
    label: string | null;
};

const FormErrors = createContext<Record<string, string>>({});

const buttonClass = (variant: Variant) =>
    variant === "primary" ? "button" : `button ${variant}`;

// A file entry reads as empty text.
export function formText(data: FormData, name: string) {
    const value = data.get(name);
    return typeof value === "string" ? value : "";
}

// Shows the server's refusal of each named field on that field.
export function FieldErrors({
    value,
    children,
}: {
    value: Record<string, string>;
    children: ReactNode;
}) {
    return <FormErrors value={value}>{children}</FormErrors>;
}

export function useErrorMessage() {
    const t = useTranslations("Common");
    return (error: unknown) => displayMessage(error, t("unexpected"));
}

export function useWriteErrorMessage() {
    const common = useTranslations("Common");
    const t = useTranslations("Errors");
    return (
        error: unknown,
        { fallback = common("unexpected") }: { fallback?: string } = {},
    ) =>
        error instanceof UnconfirmedError
            ? t("unconfirmed")
            : displayMessage(error, fallback);
}

export function useErrorTitle() {
    const t = useTranslations("Errors");
    return (error: unknown, title: string) =>
        error instanceof UnconfirmedError ? t("unconfirmedTitle") : title;
}

export function UnconfirmedTitle({ error }: { error: unknown }) {
    const t = useTranslations("Errors");
    return error instanceof UnconfirmedError ? (
        <strong>{t("unconfirmedTitle")}</strong>
    ) : null;
}

// The notice of a write whose answer was lost, for as long as its owner keeps that write; `repeatable` only while
// the next send is that very request and can be sent.
export function UnconfirmedNotice({
    repeatable,
    lead,
}: {
    repeatable: boolean;
    lead?: string;
}) {
    const t = useTranslations("Errors");
    return (
        <Notice error>
            <strong>{t("unconfirmedTitle")}</strong>
            <p>
                {lead && `${lead} `}
                {t(repeatable ? "unconfirmedRepeatable" : "unconfirmed")}
            </p>
        </Notice>
    );
}

export function WriteFailure({
    error,
    lead,
    children,
}: {
    error: unknown;
    lead?: string;
    children?: ReactNode;
}) {
    const message = useWriteErrorMessage()(error);
    return (
        <Notice error>
            <UnconfirmedTitle error={error} />
            <p>
                {lead && `${lead} `}
                {message}
                {children}
            </p>
        </Notice>
    );
}

function describedBy(...ids: (string | false | undefined)[]) {
    return ids.filter(Boolean).join(" ") || undefined;
}

type FieldFeedback = {
    message: string;
    status: "valid" | "invalid" | "dismissed";
};

function useControl(
    name: string | undefined,
    hint?: string,
    feedback?: FieldFeedback,
) {
    const id = useId();
    const error = useContext(FormErrors)[name ?? ""];
    return {
        id,
        error,
        props: {
            id,
            name,
            "aria-invalid":
                error || feedback?.status === "invalid" ? true : undefined,
            "aria-describedby": describedBy(
                !!error && `${id}-error`,
                !!feedback &&
                    feedback.status !== "dismissed" &&
                    `${id}-feedback`,
                !!hint && `${id}-hint`,
            ),
        },
    };
}

export function useFieldError(name: string) {
    return useContext(FormErrors)[name];
}

function Messages({
    id,
    hint,
    hintEnd,
    warningHint,
    error,
    feedback,
}: {
    id: string;
    hint?: string;
    hintEnd?: ReactNode;
    warningHint?: boolean;
    error?: string;
    feedback?: FieldFeedback;
}) {
    return (
        <>
            {error && (
                <span className="field-error" id={`${id}-error`}>
                    {error}
                </span>
            )}
            {feedback && (
                <span
                    className="field-error"
                    id={`${id}-feedback`}
                    aria-hidden={feedback.status === "dismissed" || undefined}
                >
                    {feedback.message}
                </span>
            )}
            {hint && (
                <span
                    className={`field-hint${warningHint ? " field-warning" : hintEnd ? " pw-hint" : ""}`}
                    id={`${id}-hint`}
                >
                    {hintEnd ? (
                        <>
                            <span>{hint}</span>
                            {hintEnd}
                        </>
                    ) : (
                        hint
                    )}
                </span>
            )}
        </>
    );
}

export function Field({
    label,
    name,
    type = "text",
    required = false,
    hint,
    hintEnd,
    action,
    warningHint,
    feedback,
    onChange,
    ref,
    ...input
}: {
    label: string;
    name: string;
    type?: string;
    defaultValue?: string | number;
    value?: string;
    disabled?: boolean;
    required?: boolean;
    min?: number | string;
    max?: number | string;
    step?: string;
    pattern?: string;
    title?: string;
    placeholder?: string;
    autoComplete?: string;
    autoCapitalize?: string;
    autoCorrect?: string;
    spellCheck?: boolean;
    inputMode?: "decimal" | "numeric";
    hint?: string;
    hintEnd?: ReactNode;
    action?: ReactNode;
    warningHint?: boolean;
    feedback?: FieldFeedback;
    maxLength?: number;
    minLength?: number;
    onChange?: ChangeEventHandler<HTMLInputElement>;
    onBlur?: FocusEventHandler<HTMLInputElement>;
    onClick?: MouseEventHandler<HTMLInputElement>;
    onInvalid?: FormEventHandler<HTMLInputElement>;
    onInput?: InputEventHandler<HTMLInputElement>;
    onKeyDown?: KeyboardEventHandler<HTMLInputElement>;
    onPaste?: ClipboardEventHandler<HTMLInputElement>;
    ref?: Ref<HTMLInputElement>;
}) {
    const isDate = type === "date" || type === "datetime-local";
    const uncontrolled = isDate && input.value === undefined;
    const [uncontrolledValue, setUncontrolledValue] = useState<string>(() =>
        typeof input.defaultValue === "string" ? input.defaultValue : "",
    );
    const inputRef = useRef<HTMLInputElement | null>(null);
    useEffect(() => {
        if (!uncontrolled) return;
        const form = inputRef.current?.form;
        if (!form) return;
        const onReset = () => {
            queueMicrotask(() => {
                if (inputRef.current)
                    setUncontrolledValue(inputRef.current.value);
            });
        };
        form.addEventListener("reset", onReset);
        return () => form.removeEventListener("reset", onReset);
    }, [uncontrolled]);
    const dateEcho = useDateEcho(
        isDate ? (input.value ?? uncontrolledValue) : undefined,
    );
    const control = useControl(name, hint, feedback);
    const dateEchoId = dateEcho ? `${control.id}-date` : undefined;
    const ariaDescribedBy = describedBy(
        control.props["aria-describedby"],
        dateEchoId,
    );
    const assignRef = (node: HTMLInputElement | null) => {
        inputRef.current = node;
        if (typeof ref === "function") ref(node);
        else if (ref) ref.current = node;
    };
    const inputEl = (
        <input
            {...input}
            {...control.props}
            ref={assignRef}
            aria-describedby={ariaDescribedBy}
            type={type}
            required={required}
            onChange={(event) => {
                if (uncontrolled)
                    setUncontrolledValue(event.currentTarget.value);
                onChange?.(event);
            }}
        />
    );
    return (
        <div className="field">
            <label htmlFor={control.id}>{label}</label>
            {action ? (
                <div className="pw-wrap">
                    {inputEl}
                    {action}
                </div>
            ) : (
                inputEl
            )}
            {dateEcho && (
                <span className="field-hint field-date-echo" id={dateEchoId}>
                    {dateEcho}
                </span>
            )}
            <Messages
                id={control.id}
                hint={hint}
                hintEnd={hintEnd}
                warningHint={warningHint}
                error={control.error}
                feedback={feedback}
            />
        </div>
    );
}

export function Select({
    label,
    hideLabel = false,
    name,
    children,
    required = false,
    hint,
    warningHint,
    ...select
}: {
    label: string;
    hideLabel?: boolean;
    name?: string;
    children: ReactNode;
    defaultValue?: string;
    value?: string;
    disabled?: boolean;
    required?: boolean;
    hint?: string;
    warningHint?: boolean;
    onChange?: ChangeEventHandler<HTMLSelectElement>;
    ref?: Ref<HTMLSelectElement>;
}) {
    const control = useControl(name, hint);
    return (
        <div className="field">
            <label
                htmlFor={control.id}
                className={hideLabel ? "sr-only" : undefined}
            >
                {label}
            </label>
            <select {...select} {...control.props} required={required}>
                {children}
            </select>
            <Messages
                id={control.id}
                hint={hint}
                warningHint={warningHint}
                error={control.error}
            />
        </div>
    );
}

export function TextAreaField({
    label,
    name,
    required = false,
    hint,
    ...textarea
}: {
    label: string;
    name: string;
    defaultValue?: string;
    maxLength?: number;
    required?: boolean;
    hint?: string;
}) {
    const control = useControl(name, hint);
    return (
        <div className="field">
            <label htmlFor={control.id}>{label}</label>
            <textarea {...textarea} {...control.props} required={required} />
            <Messages id={control.id} hint={hint} error={control.error} />
        </div>
    );
}

type PlainControl = { label: ReactNode; children: ReactNode };
type DescribedControl = {
    label: ReactNode;
    hint?: string;
    error?: string;
    children: (describedBy: string | undefined) => ReactNode;
};

function described(
    props: PlainControl | DescribedControl,
): props is DescribedControl {
    return typeof props.children === "function";
}

export function ControlField(props: PlainControl | DescribedControl) {
    const id = useId();
    if (!described(props))
        return (
            <label className="field">
                {props.label}
                {props.children}
            </label>
        );
    return (
        <div className="field">
            <label className="field-control">
                {props.label}
                {props.children(
                    describedBy(
                        !!props.error && `${id}-error`,
                        !!props.hint && `${id}-hint`,
                    ),
                )}
            </label>
            <Messages id={id} hint={props.hint} error={props.error} />
        </div>
    );
}

export function CheckboxField({
    label,
    name,
    hint,
    onChange,
    ...input
}: {
    label: string;
    name?: string;
    hint?: string;
    checked?: boolean;
    defaultChecked?: boolean;
    required?: boolean;
    disabled?: boolean;
    onChange?: (checked: boolean) => void;
}) {
    const control = useControl(name, hint);
    return (
        <>
            <label className="check-field">
                <input
                    {...input}
                    {...control.props}
                    type="checkbox"
                    onChange={
                        onChange && ((event) => onChange(event.target.checked))
                    }
                />{" "}
                {label}
            </label>
            <Messages id={control.id} hint={hint} error={control.error} />
        </>
    );
}

function labelText(control: unknown): string | null {
    const label =
        control instanceof HTMLInputElement ||
        control instanceof HTMLSelectElement ||
        control instanceof HTMLTextAreaElement
            ? control.labels?.[0]
            : undefined;
    if (!label) return null;
    const copy = label.cloneNode(true) as HTMLElement;
    copy.querySelectorAll(
        "input, select, textarea, button, .field-hint, .field-error",
    ).forEach((element) => element.remove());
    return copy.textContent?.trim() || null;
}

// Checkboxes or radios that share a name answer as one group, named by their fieldset's legend.
function groupLabel(control: Node | undefined): string | null {
    if (
        !(control instanceof HTMLInputElement) ||
        (control.type !== "checkbox" && control.type !== "radio")
    )
        return null;
    const legend = control
        .closest("fieldset")
        ?.querySelector(":scope > legend");
    return legend?.textContent?.trim() || null;
}

export function fieldEntries(
    form: HTMLFormElement | null,
    fields: Record<string, string>,
): FieldEntry[] {
    return Object.entries(fields)
        .filter(([, message]) => message)
        .map(([name, message]) => {
            const control = form?.elements.namedItem(name);
            return {
                name,
                message,
                label:
                    control instanceof RadioNodeList
                        ? (groupLabel(control[0]) ?? labelText(control[0]))
                        : labelText(control),
            };
        });
}

export function FormAlert({
    alertRef,
    title,
    message,
    entries = [],
    onSelect,
    children,
}: {
    alertRef?: RefObject<HTMLDivElement | null>;
    title: string;
    message: string;
    entries?: FieldEntry[];
    onSelect?: (name: string) => void;
    children?: ReactNode;
}) {
    const repeated = entries.some((entry) => entry.message === message);
    return (
        <div
            className="notice error form-errors"
            role="alert"
            tabIndex={-1}
            ref={alertRef}
        >
            <strong>{title}</strong>
            {message && !repeated && <p>{message}</p>}
            {children}
            {entries.length > 0 && (
                <ul>
                    {entries.map((entry) => (
                        <li key={entry.name}>
                            {entry.label ? (
                                <button
                                    type="button"
                                    className="text-button"
                                    onClick={() => onSelect?.(entry.name)}
                                >
                                    {`${entry.label}: ${entry.message}`}
                                </button>
                            ) : (
                                entry.message
                            )}
                        </li>
                    ))}
                </ul>
            )}
        </div>
    );
}

type FormState =
    | { status: "idle" | "confirmed" | "success" }
    | { status: "pending"; submission: Submission }
    | {
          status: "error";
          error: unknown;
          fields: Record<string, string>;
          entries: FieldEntry[];
      };

// A submission resolves once its own changes are known applied, with the reads that follow them, or "held" when
// nothing was saved and the form still holds what was entered.
export type Submitted = void | "held" | (() => Promise<unknown>);

export async function followSubmission(submitted: Submitted) {
    if (typeof submitted === "function") await submitted();
}

type OwnerWrite = "unanswered" | "confirmed" | null;

export function ActionForm({
    children,
    submit,
    onSubmit,
    permitted,
    pending,
    errorTitle,
    success,
    variant = "primary",
    onEdit,
    attempt,
    repeatSubmit,
    actions,
    guard = true,
    unsaved = false,
}: {
    children: ReactNode;
    submit: string;
    onSubmit: (data: FormData) => Promise<Submitted>;
    onEdit?: (data: FormData) => void;
    permitted?: boolean;
    // The owner's own write: a form mounted again meanwhile shows it, cannot send it twice and asks only while unanswered.
    pending?: OwnerWrite;
    errorTitle?: string;
    success?: string | null;
    variant?: Variant;
    // The owner's write whose answer was lost, while it keeps it: whether a submission of `data` sends it again.
    attempt?: { repeats: (data: FormData) => boolean } | null;
    repeatSubmit?: string;
    actions?: ReactNode;
    guard?: boolean;
    unsaved?: boolean;
}) {
    const t = useTranslations("Common");
    const errors = useTranslations("Errors");
    const writeErrorMessage = useWriteErrorMessage();
    const errorHeading = useErrorTitle();
    const canManage = useCanManageWorkspace();
    const canSubmit = permitted ?? canManage;
    const [state, setState] = useState<FormState>({ status: "idle" });
    // Whether the form as it now stands, valid and submittable, would send the owner's attempt.
    const [sendsRepeat, setSendsRepeat] = useState(false);
    // Edited, or sent and held, since the last save.
    const [dirty, setDirty] = useState(false);
    const submitting = state.status === "pending";
    const busy = !!pending || submitting || state.status === "confirmed";
    useSubmissionGuard(guard && submitting ? state.submission : null);
    useLeaveGuard(
        guard &&
            (unsaved ||
                !!attempt ||
                (!submitting &&
                    pending !== "confirmed" &&
                    (dirty || pending === "unanswered")) ||
                (state.status === "error" &&
                    state.error instanceof UnconfirmedError)),
    );
    const running = useRef(false);
    const errorRef = useRef<HTMLDivElement>(null);
    const formRef = useRef<HTMLFormElement>(null);
    const submitRef = useRef<HTMLButtonElement>(null);
    useEffect(() => {
        if (state.status === "error") errorRef.current?.focus();
    }, [state]);
    // An enclosing fieldset can disable the submit control without this form knowing.
    const submittable = () => {
        const button = submitRef.current;
        return !!button && !button.matches(":disabled");
    };
    // Read after every commit, since a field mounted or removed by its owner fires no change.
    const measure = () => {
        const form = formRef.current;
        setSendsRepeat(
            !!form &&
                !!attempt &&
                submittable() &&
                form.checkValidity() &&
                attempt.repeats(new FormData(form)),
        );
    };
    useLayoutEffect(measure);
    const repeats = !!attempt && canSubmit && !busy && sendsRepeat;
    // The owner's attempt tells its own lost answer; every other answer is told beside it.
    const answer =
        state.status === "error" &&
        !(attempt && state.error instanceof UnconfirmedError)
            ? state
            : null;
    return (
        <form
            ref={formRef}
            className={canSubmit ? undefined : "readonly-form"}
            onChange={(event) => {
                setDirty(true);
                onEdit?.(new FormData(event.currentTarget));
                if (state.status === "success") setState({ status: "idle" });
                measure();
            }}
            onSubmit={(event) =>
                void (async () => {
                    event.preventDefault();
                    if (!canSubmit || busy || running.current || !submittable())
                        return;
                    running.current = true;
                    const data = new FormData(event.currentTarget);
                    measure();
                    const own = submission();
                    setState({ status: "pending", submission: own });
                    try {
                        const submitted = await onSubmit(data);
                        if (submitted === "held") {
                            setDirty(true);
                            setState({ status: "idle" });
                            return;
                        }
                        own.confirm();
                        setState({ status: "confirmed" });
                        setDirty(false);
                        await followSubmission(submitted);
                        setState({ status: "success" });
                    } catch (error) {
                        const fields =
                            error instanceof ApiError ? error.fields : {};
                        setState({
                            status: "error",
                            error,
                            fields,
                            entries: fieldEntries(formRef.current, fields),
                        });
                    } finally {
                        running.current = false;
                    }
                })()
            }
        >
            {answer && (
                <FormAlert
                    alertRef={errorRef}
                    title={errorHeading(
                        answer.error,
                        errorTitle ?? t("saveFailed"),
                    )}
                    message={writeErrorMessage(answer.error)}
                    entries={answer.entries}
                    onSelect={(name) => {
                        const field = formRef.current?.elements.namedItem(name);
                        const control =
                            field instanceof RadioNodeList ? field[0] : field;
                        if (control instanceof HTMLElement) control.focus();
                    }}
                />
            )}
            {attempt && (
                <FormAlert
                    alertRef={answer ? undefined : errorRef}
                    title={errors("unconfirmedTitle")}
                    message={errors(
                        repeats ? "unconfirmedRepeatable" : "unconfirmed",
                    )}
                />
            )}
            <FormErrors value={answer ? answer.fields : {}}>
                <fieldset disabled={!canSubmit || busy}>
                    {children}
                    {canSubmit && (
                        <div className="form-footer">
                            <button
                                ref={submitRef}
                                className={buttonClass(variant)}
                                type="submit"
                            >
                                {busy
                                    ? t("saving")
                                    : (repeats && repeatSubmit) || submit}
                            </button>
                            {actions}
                            <span className="form-status" aria-live="polite">
                                {state.status === "success" && success !== null
                                    ? (success ?? t("saved"))
                                    : ""}
                            </span>
                        </div>
                    )}
                </fieldset>
            </FormErrors>
        </form>
    );
}

export function AsyncButton({
    children,
    onClick,
    permitted,
    variant = "primary",
    errorTitle,
    success,
    label,
    disabled = false,
}: {
    children: string;
    onClick: () => Promise<void>;
    permitted?: boolean;
    variant?: Variant;
    errorTitle?: string;
    success?: string;
    label?: string;
    disabled?: boolean;
}) {
    const t = useTranslations("Common");
    const writeErrorMessage = useWriteErrorMessage();
    const errorHeading = useErrorTitle();
    const announce = useAnnounce();
    const canManage = useCanManageWorkspace();
    const [state, setState] = useState<
        { status: "idle" | "pending" } | { status: "error"; error: unknown }
    >({ status: "idle" });
    const running = useRef(false);
    const alertRef = useRef<HTMLDivElement>(null);
    useEffect(() => {
        if (state.status === "error") alertRef.current?.focus();
    }, [state]);
    if (!(permitted ?? canManage)) return null;
    return (
        <div className="async-action">
            {state.status === "error" && (
                <FormAlert
                    alertRef={alertRef}
                    title={errorHeading(
                        state.error,
                        errorTitle ?? t("actionFailed"),
                    )}
                    message={writeErrorMessage(state.error)}
                />
            )}
            <button
                type="button"
                className={buttonClass(variant)}
                aria-label={state.status === "pending" ? undefined : label}
                disabled={disabled || state.status === "pending"}
                onClick={() =>
                    void (async () => {
                        if (running.current) return;
                        running.current = true;
                        setState({ status: "pending" });
                        try {
                            await onClick();
                            setState({ status: "idle" });
                            if (success) announce(success);
                        } catch (error) {
                            setState({ status: "error", error });
                        } finally {
                            running.current = false;
                        }
                    })()
                }
            >
                {state.status === "pending" ? t("working") : children}
            </button>
        </div>
    );
}
