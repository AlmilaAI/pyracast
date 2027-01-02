"use client";
import { useTranslations } from "next-intl";
import {
    useEffect,
    useEffectEvent,
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type ReactNode,
} from "react";
import { flushSync } from "react-dom";
import { isLanguage } from "@/i18n/language";
import type { Region, RegionScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import {
    ApiError,
    DisplayError,
    answerLost,
    liftedInPlace,
} from "@/lib/api/errors";
import { useRefresh } from "@/lib/api/query";
import { routes } from "@/lib/routes";
import { useUnreachable } from "@/features/workspace/unreachable";
import {
    ActionForm,
    AsyncButton,
    CheckboxField,
    Select,
    useErrorMessage,
} from "@/ui/form";
import { AppLink } from "@/ui/app-link";
import { Notice } from "@/ui/ui";
import {
    controlsOf,
    formOf,
    identity,
    reminderBody,
    typedIdentity,
    type Control,
    type Form,
} from "./reminder-body";
import {
    edited,
    type Addresses,
    type Answer,
    type Base,
    type Body,
    type Choice,
    type Desk,
    type Draft,
    type Ending,
    type Previewed,
    type Role,
} from "./reminder-draft";
import styles from "./reminder-recipients.module.css";
import { RemoveReminderRow, useReminderRows } from "./reminder-rows";
import { ReminderTiming } from "./reminder-timing";

const PATH = "/api/tenants/{tenant_id}/regions/{region_id}/reminders/";
const PREVIEW =
    "/api/tenants/{tenant_id}/regions/{region_id}/reminders/preview/";

type Reviewed = { body: Body; answer: Previewed; draft: Draft };
type Review =
    | { status: "closed" | "previewing" | "saving" }
    | ({ status: "open" | "confirming" } & Reviewed)
    | ({ status: "failed"; message: string } & Reviewed);
const CLOSED: Review = { status: "closed" };
const UNKNOWN: Ending = { outcome: "unknown", path: "unknown" };
const SAVED: Ending = { outcome: "saved", path: "saved" };

function endingOf(error: unknown, write: boolean): Ending | null {
    if (!(error instanceof ApiError)) return write ? UNKNOWN : null;
    if (error.status === 403 && !liftedInPlace(error))
        return {
            outcome:
                error.code === "workspace_admin_required" ? "lost" : "refused",
            path: "refusal",
        };
    if (error.status === 409)
        return {
            outcome:
                error.code === "reminder_schedule_changed" ||
                error.code === "reminder_disclosure_changed"
                    ? "changed"
                    : "refused",
            path: "conflict",
        };
    const unanswered =
        answerLost(error) ||
        error.status >= 500 ||
        (error.status >= 200 && error.status < 300);
    return write && unanswered ? UNKNOWN : null;
}

const OPTIONS = [null, "to", "cc", "bcc"] as const satisfies readonly Choice[];

type Listed = { address: string; outside: boolean };

function groupsOf(answer: Answer) {
    const { members, added } = answer.addresses ?? { members: [], added: [] };
    const seen = new Set<string>();
    const to: Listed[] = [];
    const cc: Listed[] = [];
    const place = (address: string, placement: Role, outside: boolean) => {
        const key = identity(address);
        if (placement === "bcc" || seen.has(key)) return;
        seen.add(key);
        (placement === "to" ? to : cc).push({ address, outside });
    };
    if (answer.include_workspace_members)
        for (const member of members)
            place(member.address, member.placement, false);
    for (const item of added)
        if (item.eligible)
            place(item.address, item.placement, !item.memberships.length);
    return {
        to,
        cc,
        hidden: Math.max(0, answer.recipient_count - to.length - cc.length),
    };
}

function Group({ label, items }: { label: string; items: Listed[] }) {
    const t = useTranslations("Reminders");
    if (!items.length) return null;
    return (
        <>
            <dt>{label}</dt>
            {items.map((item, index) => (
                <dd key={index}>
                    {item.address}
                    {item.outside && (
                        <span className={styles.outside}>
                            {t("outsideMark")}
                        </span>
                    )}
                </dd>
            ))}
        </>
    );
}

type RecipientGroups = ReturnType<typeof groupsOf>;

function Groups({ to, cc, hidden }: RecipientGroups) {
    const t = useTranslations("Reminders");
    return (
        <>
            {to.length + cc.length > 0 && (
                <dl className={styles.groups}>
                    <Group label={t("roles.to")} items={to} />
                    <Group label={t("copyGroup")} items={cc} />
                </dl>
            )}
            {!to.length && cc.length > 0 && (
                <p className={styles.warning}>{t("noToWarning")}</p>
            )}
            <p>{t("summaryHidden", { count: hidden })}</p>
        </>
    );
}

function VisibleRecipients({ answer }: { answer: Answer }) {
    const t = useTranslations("Reminders");
    const shown = groupsOf(answer);
    return (
        <div className={styles.summary}>
            <h3>{t("whoSeesWhat")}</h3>
            {answer.recipient_count > 0 ? (
                <>
                    <Groups {...shown} />
                    {!shown.to.length && !shown.cc.length && (
                        <p className={styles.warning}>
                            {t("allHiddenWarning")}
                        </p>
                    )}
                </>
            ) : (
                <p>{t("nobodyReceives")}</p>
            )}
        </div>
    );
}

function RecipientProblems({
    answer,
    addresses,
}: {
    answer: Answer;
    addresses: Addresses;
}) {
    const t = useTranslations("Reminders");
    const stopped = new Set(addresses.stopped?.map(identity));
    return (
        <>
            {answer.state === "over_recipient_limit" && (
                <Notice warning>
                    {t("recipientLimitExceeded", {
                        limit: answer.recipient_limit,
                    })}
                </Notice>
            )}
            {addresses.added
                .filter(
                    (item) =>
                        !item.eligible && !stopped.has(identity(item.address)),
                )
                .map((item, index) => (
                    <p key={index} className="fine">
                        {t("addsNoRecipient", { address: item.address })}
                    </p>
                ))}
        </>
    );
}

function ReviewDialog({
    review,
    confirm,
    cancel,
}: {
    review: Extract<Review, { body: unknown }>;
    confirm: () => void;
    cancel: () => void;
}) {
    const t = useTranslations("Reminders");
    const common = useTranslations("Common");
    const id = useId();
    const dialog = useRef<HTMLDialogElement>(null);
    const heading = useRef<HTMLHeadingElement>(null);
    const alert = useRef<HTMLDivElement>(null);
    const confirming = review.status === "confirming";
    const cancelWhenIdle = () => {
        if (!confirming) cancel();
    };
    const groups = groupsOf(review.answer);
    useLayoutEffect(() => {
        dialog.current?.showModal();
        heading.current?.focus();
    }, []);
    useLayoutEffect(() => {
        if (dialog.current && !dialog.current.open) dialog.current.showModal();
    });
    useEffect(() => {
        if (review.status === "failed") alert.current?.focus();
    }, [review]);
    return (
        <dialog
            ref={dialog}
            className={styles.dialog}
            aria-labelledby={`${id}-title`}
            aria-describedby={`${id}-sentence`}
            onCancel={(event) => {
                event.preventDefault();
                cancelWhenIdle();
            }}
            onClose={cancelWhenIdle}
        >
            <h2 id={`${id}-title`} tabIndex={-1} ref={heading}>
                {t("reviewTitle")}
            </h2>
            <p id={`${id}-sentence`}>{t("reviewSentence")}</p>
            <Groups {...groups} />
            {!groups.to.length && !groups.cc.length && (
                <p>{t("noAddressShown")}</p>
            )}
            {review.status === "failed" && (
                <div
                    className="notice error"
                    role="alert"
                    tabIndex={-1}
                    ref={alert}
                >
                    <strong>{common("saveFailed")}</strong>
                    <p>{review.message}</p>
                </div>
            )}
            <div className={styles.actions}>
                <button
                    type="button"
                    className="button"
                    aria-disabled={confirming}
                    onClick={confirm}
                >
                    {confirming ? common("saving") : t("confirmSave")}
                </button>
                <button
                    type="button"
                    className="button secondary"
                    aria-disabled={confirming}
                    onClick={cancelWhenIdle}
                >
                    {t("backToEditing")}
                </button>
            </div>
        </dialog>
    );
}

function RoleControl({
    name,
    address,
    checked,
    choose,
}: {
    name: string;
    address: string;
    checked: Choice;
    choose: (choice: Choice) => void;
}) {
    const t = useTranslations("Reminders");
    return (
        <fieldset className={styles.roles}>
            <legend className="sr-only">{t("roleGroup", { address })}</legend>
            {OPTIONS.map((value) => (
                <label key={value ?? "default"} className={styles.segment}>
                    <input
                        type="radio"
                        name={name}
                        value={value ?? "default"}
                        checked={checked === value}
                        onChange={() => choose(value)}
                    />
                    {value ? t(`roles.${value}`) : t("defaultRole")}
                </label>
            ))}
        </fieldset>
    );
}

function RecipientSection({
    answer,
    addresses,
    form,
    controls,
    draft,
    mark,
    update,
}: {
    answer: Answer;
    addresses: Addresses;
    form: Form;
    controls: Map<string, Control>;
    draft: Draft;
    mark: (address: string) => ReactNode;
    update: (change: (draft: Draft) => Draft) => void;
}) {
    const t = useTranslations("Reminders");
    const visible = !form.hide;
    const { prefix, setText, remove, append } = useReminderRows(
        form.rows,
        (change) =>
            update((now) => ({ ...now, rows: change(now.rows ?? form.rows) })),
    );
    const added = new Map(
        addresses.added.map((item) => [identity(item.address), item]),
    );
    const members = new Map(
        addresses.members.map((member) => [identity(member.address), member]),
    );
    const choiceOf = (control: Control, stored: Choice) => {
        const decision = draft.decisions.get(control.key);
        return decision ? decision.role : stored;
    };
    const choose = (choices: Control[], role: Choice) =>
        update((now) => {
            const decisions = new Map(now.decisions);
            for (const { target, key } of choices)
                decisions.set(key, { ...target, role });
            return { ...now, decisions };
        });
    const shownMembers = visible && form.include;
    const membersTitle = t("workspaceMembers", {
        count: (shownMembers
            ? addresses.members
            : addresses.workspace_recipients
        ).length,
    });
    const noMembers = <p className="fine">{t("noWorkspaceMembers")}</p>;
    const placement = (
        name: string,
        address: string,
        role: Choice,
        control: Control,
    ) => (
        <RoleControl
            name={`${prefix}-${name}`}
            address={address}
            checked={choiceOf(control, role)}
            choose={(choice) => choose([control], choice)}
        />
    );
    const shown = [...controls.values()].filter((control) =>
        control.target.kind === "member"
            ? shownMembers
            : visible && control.sent,
    );
    return (
        <fieldset className={styles.fieldset}>
            <legend>
                {t("recipientsOfLimit", {
                    count: answer.recipient_count,
                    limit: answer.recipient_limit,
                })}
            </legend>
            <RecipientProblems answer={answer} addresses={addresses} />
            <CheckboxField
                label={t("hideRecipients")}
                name="hide_recipients"
                checked={form.hide}
                onChange={(hide) => update((now) => ({ ...now, hide }))}
            />
            <CheckboxField
                label={t("includeWorkspaceMembers")}
                name="include_workspace_members"
                checked={form.include}
                onChange={(include) => update((now) => ({ ...now, include }))}
            />
            {shownMembers ? (
                <>
                    <h3 className={styles.listHeading}>{membersTitle}</h3>
                    {addresses.members.length ? (
                        <ul className={styles.members}>
                            {addresses.members.map((member) => {
                                const id = member.memberships.join();
                                const control = controls.get(
                                    identity(member.address),
                                );
                                return (
                                    <li key={id} className={styles.member}>
                                        <span className={styles.identity}>
                                            <span>{member.address}</span>
                                            <span className="field-hint">
                                                {t(`kinds.${member.kind}`)}
                                            </span>
                                            {mark(member.address)}
                                        </span>
                                        {control?.target.kind === "member"
                                            ? placement(
                                                  `m-${id}`,
                                                  member.address,
                                                  member.role,
                                                  control,
                                              )
                                            : control?.sent && (
                                                  <span
                                                      className={styles.state}
                                                  >
                                                      {t(
                                                          "setUnderOtherAddresses",
                                                      )}
                                                  </span>
                                              )}
                                    </li>
                                );
                            })}
                        </ul>
                    ) : (
                        noMembers
                    )}
                </>
            ) : (
                <details
                    className="reminder-members"
                    open={addresses.workspace_recipients.some(
                        (email) => !!mark(email),
                    )}
                >
                    <summary>{membersTitle}</summary>
                    {addresses.workspace_recipients.length ? (
                        <ul>
                            {addresses.workspace_recipients.map(
                                (email, index) => (
                                    <li key={index}>
                                        {email} {mark(email)}
                                    </li>
                                ),
                            )}
                        </ul>
                    ) : (
                        noMembers
                    )}
                </details>
            )}
            <fieldset>
                <legend>{t("otherAddresses")}</legend>
                {answer.files_plan && answer.recipient_count < 2 && (
                    <p className="fine">{t("planFiler")}</p>
                )}
                {form.rows.map((row, index) => {
                    const id = `${prefix}-${row.id}`;
                    const key = typedIdentity(row.text);
                    const item = added.get(key);
                    const member = members.get(key);
                    const control = controls.get(key);
                    const pending = visible && !!key && !item;
                    return (
                        <div className={styles.entry} key={row.id}>
                            <div className={styles.row}>
                                <label className="field" htmlFor={id}>
                                    {t("emailAddress", { index: index + 1 })}
                                    <input
                                        id={id}
                                        name="recipients"
                                        type="email"
                                        autoCapitalize="none"
                                        autoCorrect="off"
                                        value={row.text}
                                        aria-describedby={
                                            pending ? `${id}-role` : undefined
                                        }
                                        onChange={(event) =>
                                            setText(
                                                row.id,
                                                event.currentTarget.value,
                                            )
                                        }
                                    />
                                </label>
                                {form.rows.length > 1 && (
                                    <RemoveReminderRow
                                        label={t("removeEmailAddress", {
                                            index: index + 1,
                                        })}
                                        onRemove={() => remove(row, index)}
                                    />
                                )}
                            </div>
                            {mark(key)}
                            {visible &&
                                item &&
                                control?.target.kind === "typed" && (
                                    <div className={styles.placement}>
                                        {placement(
                                            `t-${row.id}`,
                                            item.address,
                                            item.role,
                                            control,
                                        )}
                                        {member && (
                                            <span className="field-hint">
                                                {t(`kinds.${member.kind}`)}
                                            </span>
                                        )}
                                    </div>
                                )}
                            {pending && (
                                <p className="fine" id={`${id}-role`}>
                                    {t("roleOnceSaved")}
                                </p>
                            )}
                        </div>
                    );
                })}
                <button
                    className="button secondary"
                    type="button"
                    onClick={append}
                >
                    {t("addAddress")}
                </button>
            </fieldset>
            {shown.length > 0 && (
                <button
                    type="button"
                    className="button secondary"
                    onClick={() => choose(shown, null)}
                >
                    {t("useDefaults")}
                </button>
            )}
        </fieldset>
    );
}

function StoppedRecipients({
    addresses,
    scope,
}: {
    addresses: string[];
    scope: RegionScope;
}) {
    const t = useTranslations("Reminders");
    const refresh = useRefresh();
    return (
        <section aria-label={t("stoppedRecipients")}>
            <h3>{t("stoppedRecipients")}</h3>
            <p className="fine">{t("resumeHint")}</p>
            <ul className="member-list">
                {addresses.map((address) => (
                    <li key={address} className="workspace-member">
                        <span>{address}</span>
                        <AsyncButton
                            variant="secondary"
                            label={t("resumeAddress", { address })}
                            onClick={async () => {
                                await api.post(
                                    "/api/tenants/{tenant_id}/regions/{region_id}/reminders/resume/",
                                    {
                                        path: scope,
                                        body: { address },
                                    },
                                );
                                await refresh.workspace(scope.tenant_id);
                            }}
                        >
                            {t("resumeSending")}
                        </AsyncButton>
                    </li>
                ))}
            </ul>
        </section>
    );
}

function UnreachableMark({ tenantId }: { tenantId: number }) {
    const t = useTranslations("UnreachableAddresses");
    return (
        <AppLink href={routes.members(tenantId)} className={styles.unreachable}>
            {t("mark")}
        </AppLink>
    );
}

export function ReminderEditor({
    answer,
    addresses,
    desk,
    scope,
    region,
}: {
    answer: Answer;
    addresses: Addresses;
    desk: Desk;
    scope: RegionScope;
    region: Region;
}) {
    const t = useTranslations("Reminders");
    const errorMessage = useErrorMessage();
    const tooMany = (error: unknown) =>
        error instanceof ApiError && error.code === "recipient_limit_exceeded"
            ? new DisplayError(
                  t("chooseAtMost", { limit: answer.recipient_limit }),
              )
            : error;
    const [review, setReview] = useState(CLOSED);
    const wrapper = useRef<HTMLDivElement>(null);
    const unreachable = new Set(
        useUnreachable(scope.tenant_id).data?.addresses.flatMap(
            (card) => card.came_back,
        ),
    );
    const mark = (address: string) =>
        unreachable.has(identity(address)) && (
            <UnreachableMark tenantId={scope.tenant_id} />
        );
    const { draft } = desk.panel;
    const form = formOf(answer, draft);
    const opened: Base = {
        revision: answer.revision,
        member_set: answer.member_set,
    };
    const update = (change: (draft: Draft) => Draft) =>
        desk.change((now) => {
            const started = edited(now.draft);
            return {
                ...now,
                outcome: started ? now.outcome : "none",
                draft: {
                    ...change(now.draft),
                    base: started ? (now.draft.base ?? opened) : opened,
                },
            };
        });
    const controls = controlsOf(addresses, form);
    const offered = new Set(
        [...controls.values()].map((control) => control.key),
    );
    const dropped = [...draft.decisions.keys()]
        .filter((key) => !offered.has(key))
        .join("\n");
    const drop = useEffectEvent((keys: string[]) =>
        desk.change((now) => {
            const removed = keys.flatMap((key) => {
                const decision = now.draft.decisions.get(key);
                return decision ? [decision] : [];
            });
            if (!removed.length) return now;
            const decisions = new Map(now.draft.decisions);
            for (const key of keys) decisions.delete(key);
            return {
                ...now,
                draft: { ...now.draft, decisions },
                dropped: removed.map(({ address, role }) => ({
                    address,
                    role,
                })),
            };
        }),
    );
    useEffect(() => {
        if (dropped) drop(dropped.split("\n"));
    }, [dropped]);

    const submit = async () => {
        const body = reminderBody(answer, addresses, draft);
        desk.change((now) => ({ ...now, outcome: "none", dropped: [] }));
        const hidden = body.hide_recipients;
        setReview({ status: hidden ? "saving" : "previewing" });
        let previewed: Previewed | undefined;
        try {
            if (hidden) await api.put(PATH, { path: scope, body });
            else previewed = await api.post(PREVIEW, { path: scope, body });
        } catch (error) {
            const ending = endingOf(error, hidden);
            if (!ending) {
                setReview(CLOSED);
                throw tooMany(error);
            }
            return desk.finish(ending, draft);
        }
        if (!previewed) return desk.finish(SAVED, draft);
        setReview({ status: "open", body, answer: previewed, draft });
    };

    const confirm = async () => {
        if (review.status !== "open" && review.status !== "failed") return;
        const reviewed = {
            body: review.body,
            answer: review.answer,
            draft: review.draft,
        };
        setReview({ status: "confirming", ...reviewed });
        const confirmed: Body = {
            ...reviewed.body,
            disclosure: reviewed.answer.disclosure,
        };
        try {
            await api.put(PATH, { path: scope, body: confirmed });
        } catch (error) {
            const ending = endingOf(error, true);
            if (ending) return desk.finish(ending, reviewed.draft);
            return setReview({
                status: "failed",
                ...reviewed,
                message: errorMessage(tooMany(error)),
            });
        }
        desk.finish(SAVED, reviewed.draft);
    };

    const cancel = () => {
        flushSync(() => setReview(CLOSED));
        wrapper.current?.querySelector<HTMLElement>("[type=submit]")?.focus();
    };

    return (
        <>
            {!!addresses.stopped?.length && (
                <StoppedRecipients
                    addresses={addresses.stopped}
                    scope={scope}
                />
            )}
            {!answer.hide_recipients && <VisibleRecipients answer={answer} />}
            <div ref={wrapper}>
                <ActionForm
                    submit={t("saveReminders")}
                    pending={review.status === "closed" ? null : "unanswered"}
                    unsaved={edited(draft)}
                    success={null}
                    onSubmit={submit}
                >
                    <CheckboxField
                        label={t("enableForecastEmailsForThisPlant")}
                        name="enabled"
                        checked={form.enabled}
                        onChange={(enabled) =>
                            update((now) => ({ ...now, enabled }))
                        }
                    />
                    {region.status !== "approved" && (
                        <Notice>{t("approvalRequired")}</Notice>
                    )}
                    <ReminderTiming
                        answer={answer}
                        form={form}
                        timezone={region.timezone}
                        update={update}
                    />
                    <RecipientSection
                        answer={answer}
                        addresses={addresses}
                        form={form}
                        controls={controls}
                        draft={draft}
                        mark={mark}
                        update={update}
                    />
                    <Select
                        label={t("emailLanguage")}
                        name="language"
                        value={form.language}
                        onChange={(event) => {
                            const language = event.target.value;
                            if (isLanguage(language))
                                update((now) => ({ ...now, language }));
                        }}
                        required
                    >
                        <option value="en">English</option>
                        <option value="tr">Türkçe</option>
                    </Select>
                </ActionForm>
            </div>
            {"body" in review && (
                <ReviewDialog
                    review={review}
                    confirm={() => void confirm()}
                    cancel={cancel}
                />
            )}
        </>
    );
}
