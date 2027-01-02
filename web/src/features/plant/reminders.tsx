"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import {
    useEffect,
    useEffectEvent,
    useId,
    useRef,
    useState,
    type RefObject,
} from "react";
import { flushSync } from "react-dom";
import type { Region, RegionScope } from "@/lib/api";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import { ContactText } from "@/ui/contact-email";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { Resource } from "@/ui/resource";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { sectionUnavailable } from "@/lib/on-demand";
import {
    EMPTY,
    edited,
    updatesFollow,
    type Answer,
    type Desk,
    type Outcome,
    type Panel,
} from "./reminder-draft";
import { FirstEmail } from "./first-email";
import { ReminderOutcome } from "./reminder-line";
import { STARTS_WITH_APPROVAL } from "./first-email-at-approval";
import styles from "./reminders.module.css";
type Delivery = Answer["deliveries"][number];
const PATH = "/api/tenants/{tenant_id}/regions/{region_id}/reminders/";
const ReminderEditor = dynamic(
    () =>
        import("./reminder-recipients").then(
            (module) => module.ReminderEditor,
            sectionUnavailable,
        ),
    { loading: EditorLoading },
);
function EditorLoading() {
    const t = useTranslations("Reminders");
    return <p className="fine">{t("loadingEmailReminders")}</p>;
}

const START: Panel = { draft: EMPTY, outcome: "none", dropped: [] };

function ReminderView({ answer }: { answer: Answer }) {
    const t = useTranslations("Reminders");
    if (!answer.enabled || answer.forecasts_off_since) return null;
    const updated = updatesFollow(answer.updates, answer.send_time);
    return (
        <>
            <p>
                {t(updated ? "sendTime" : "sendTimeOnly", {
                    time: answer.send_time,
                })}
            </p>
            <dl className={styles.summary}>
                <div>
                    <dt>{t("emailLanguage")}</dt>
                    <dd>{answer.language === "tr" ? "Türkçe" : "English"}</dd>
                </div>
                <div>
                    <dt>{t("emailRecipients")}</dt>
                    <dd>
                        {t("deliveryRecipientCount", {
                            count: answer.recipient_count,
                        })}
                    </dd>
                </div>
            </dl>
        </>
    );
}

type ReminderProps = {
    scope: RegionScope;
    region: Region;
    focusFallback?: RefObject<HTMLButtonElement | null>;
};

export function Reminders(props: ReminderProps) {
    return <ReminderSettings key={props.scope.region_id} {...props} />;
}

function DeliveryRecipients({
    delivery,
    addresses,
}: {
    delivery: Delivery;
    addresses: boolean;
}) {
    const t = useTranslations("Reminders");
    if (addresses && delivery.recipient_roles)
        return delivery.recipient_roles.map(({ address, role }, index) => (
            <div key={index}>
                <span>{address}</span>{" "}
                <span className="field-hint">{t(`roles.${role}`)}</span>
            </div>
        ));
    if (addresses && delivery.recipients)
        return delivery.recipients.map((email, index) => (
            <div key={index}>{email}</div>
        ));
    if (delivery.recipient_count === null)
        return t("deliveryRecipientsUnknown");
    return t("deliveryRecipientCount", { count: delivery.recipient_count });
}

function DeliveryHistory({
    deliveries,
    timezone,
    addresses,
}: {
    deliveries: Delivery[];
    timezone: string;
    addresses: boolean;
}) {
    const t = useTranslations("Reminders");
    const format = useFormat();
    const label = useLabel();
    const time = (value: string | null | undefined) =>
        format.time(value, timezone);
    return (
        <details className="panel">
            <summary>{t("recentDeliveries")}</summary>
            {deliveries.length ? (
                <ul className={styles.deliveries}>
                    {deliveries.map((row) => (
                        <li key={row.id}>
                            <details>
                                <summary>
                                    <span>{time(row.scheduled_for)}</span>
                                    {row.is_update && (
                                        <>
                                            <span aria-hidden="true"> · </span>
                                            <span>{t("update")}</span>
                                        </>
                                    )}
                                    <span aria-hidden="true"> · </span>
                                    <StatusTag
                                        group="NotificationDeliveryStatus"
                                        value={row.status}
                                    />
                                    {!!row.returned?.length && (
                                        <>
                                            <span aria-hidden="true"> · </span>
                                            <span>
                                                {t("notReached", {
                                                    count: row.returned.length,
                                                })}
                                            </span>
                                        </>
                                    )}
                                </summary>
                                <div>
                                    <DeliveryRecipients
                                        delivery={row}
                                        addresses={addresses}
                                    />
                                    {row.returned?.map(({ address, kind }) => (
                                        <p key={address} className="fine">
                                            {t(`returns.${kind}`, { address })}
                                        </p>
                                    ))}
                                </div>
                            </details>
                            {row.forecast_status &&
                                row.forecast_status !== "current" && (
                                    <p className="fine">
                                        {label(
                                            "PreparedMessageKind",
                                            row.forecast_status,
                                        )}
                                    </p>
                                )}
                            {row.last_error && (
                                <p className="fine">
                                    {label(
                                        "NotificationDeliveryError",
                                        row.last_error,
                                    )}
                                </p>
                            )}
                        </li>
                    ))}
                </ul>
            ) : (
                <p>{t("noDeliveriesYet")}</p>
            )}
        </details>
    );
}

function OutcomeLine({
    outcome,
    kept,
    line,
}: {
    outcome: Outcome;
    kept: boolean;
    line: RefObject<HTMLParagraphElement | null>;
}) {
    const t = useTranslations("Reminders");
    const common = useTranslations("Common");
    if (outcome === "none") return null;
    return (
        <p
            className={`${styles.outcome} ${styles.focusable}`}
            tabIndex={-1}
            ref={line}
        >
            {outcome === "saved" ? common("saved") : t(`outcomes.${outcome}`)}
            {kept &&
                outcome !== "saved" &&
                outcome !== "lost" &&
                ` ${t("editsKept")}`}
        </p>
    );
}

function ReminderSettings({ scope, region, focusFallback }: ReminderProps) {
    const t = useTranslations("Reminders");
    const format = useFormat();
    const headingId = useId();
    const resource = useApiQuery(PATH, { path: scope });
    const refresh = useRefresh();
    const { manage } = useWorkspaceCapabilities();
    const [panel, setPanel] = useState(START);
    const line = useRef<HTMLParagraphElement>(null);
    const focused = useRef<EventTarget | null>(null);
    const answer = resource.data;
    const carried = !!answer?.addresses;
    const access = !manage || resource.denied ? false : answer && carried;
    const was = useRef<boolean | undefined>(undefined);
    const lose = useEffectEvent(() => {
        setPanel((now) => ({ ...now, draft: EMPTY, dropped: [] }));
        resource.discard();
    });
    useEffect(() => {
        if (access) was.current = true;
        else if (
            access === false &&
            (was.current || (was.current === undefined && carried))
        ) {
            lose();
            was.current = false;
        }
    }, [access, carried]);
    useEffect(() => {
        if (
            focused.current instanceof Node &&
            !focused.current.isConnected &&
            document.activeElement === document.body
        )
            focusFallback?.current?.focus();
    });
    const desk: Desk = {
        panel,
        change: setPanel,
        finish: ({ outcome, path }, sent) => {
            resource.discard();
            let own = false;
            flushSync(() =>
                setPanel((now) => {
                    // A new object: React skips an identical state, and the discarded read must leave in this commit.
                    if (now.draft !== sent) return { ...now };
                    own = true;
                    focused.current = null;
                    // A changed list is never merged with a stale draft: that could resend a person who left.
                    // A draft kept after an unknown outcome keeps its revision and members, so a committed save refuses it.
                    return {
                        draft:
                            outcome !== "changed" &&
                            (path === "conflict" || path === "unknown")
                                ? now.draft
                                : EMPTY,
                        outcome,
                        dropped: [],
                    };
                }),
            );
            if (own) line.current?.focus();
            if (path === "refusal") {
                if (own) was.current = false;
                void refresh.tenants();
            }
            if (path === "saved")
                void refresh.workspace(scope.tenant_id, {
                    path: PATH,
                    options: { path: scope },
                });
        },
    };
    // Nothing to set yet: a save here could only keep the email off past the approval.
    if (answer?.awaits_first_approval)
        return (
            <section className="panel" aria-labelledby={headingId}>
                <h2 id={headingId} className="sr-only">
                    {t("emailReminders")}
                </h2>
                <p>
                    {answer.first_email_to
                        ? t(STARTS_WITH_APPROVAL[answer.first_email_to])
                        : t("chooseAfterApproval")}
                    {manage &&
                        answer.first_email_to &&
                        ` ${t("changeAfterApproval")}`}
                </p>
            </section>
        );
    return (
        <div
            className={styles.panel}
            onFocus={(event) => {
                focused.current = event.target;
            }}
        >
            <section className="panel" aria-labelledby={headingId}>
                <h2 id={headingId} className="sr-only">
                    {t("emailReminders")}
                </h2>
                {answer && !(access && answer.state === "sending") && (
                    <div className={styles.stateRow}>
                        <StatusTag group="ReminderState" value={answer.state} />
                    </div>
                )}
                {answer?.forecasts_off_since && (
                    <p>
                        <ContactText
                            text={t("offSince", {
                                day: format.weekdayDay(
                                    answer.forecasts_off_since,
                                    plantDay(region.timezone),
                                ),
                                contact: contactEmail,
                            })}
                        />
                    </p>
                )}
                <div aria-live="polite">
                    <OutcomeLine
                        outcome={panel.outcome}
                        kept={edited(panel.draft)}
                        line={line}
                    />
                    {access &&
                        panel.dropped.map(({ address, role }, index) => (
                            <p key={index} className="fine">
                                {t("choiceRemoved", {
                                    address,
                                    role: role
                                        ? t(`roles.${role}`)
                                        : t("defaultRole"),
                                })}
                            </p>
                        ))}
                </div>
                <Resource
                    resource={resource}
                    loading={t("loadingEmailReminders")}
                >
                    {(answer) => (
                        <ReminderPanel
                            answer={answer}
                            desk={desk}
                            scope={scope}
                            region={region}
                        />
                    )}
                </Resource>
            </section>
            {answer && (
                <DeliveryHistory
                    deliveries={answer.deliveries}
                    timezone={region.timezone}
                    addresses={access === true}
                />
            )}
        </div>
    );
}

function ReminderPanel({
    answer,
    desk,
    scope,
    region,
}: ReminderProps & { answer: Answer; desk: Desk }) {
    const addresses = useWorkspaceCapabilities().manage
        ? answer.addresses
        : null;
    return (
        <>
            {answer.first_email ? (
                <FirstEmail wait={answer.first_email} />
            ) : (
                answer.deliveries[0] && (
                    <p className="fine" role="status">
                        <ReminderOutcome
                            outcome={answer.deliveries[0]}
                            timezone={region.timezone}
                        />
                    </p>
                )
            )}
            {addresses ? (
                <ReminderEditor
                    answer={answer}
                    addresses={addresses}
                    desk={desk}
                    scope={scope}
                    region={region}
                />
            ) : (
                <ReminderView answer={answer} />
            )}
        </>
    );
}
