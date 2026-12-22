"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { api } from "@/lib/api/client";
import {
    ApiError,
    DisplayError,
    UnconfirmedError,
    liftedInPlace,
} from "@/lib/api/errors";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import { ConfirmAction } from "@/ui/action";
import { ChangedFields, type FieldChange } from "@/ui/changed-fields";
import {
    Field,
    FieldErrors,
    FormAlert,
    fieldEntries,
    useErrorTitle,
    useWriteErrorMessage,
    type FieldEntry,
} from "@/ui/form";
import { Resource } from "@/ui/resource";
import { resourceState } from "@/ui/resource-state";
import { Notice } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import {
    endsBeforeFromLastDay,
    lastDayFromEndsBefore,
} from "./balance-group-input";
import { balanceGroupPeriodLabel } from "./balance-group-period";

type Schemas = components["schemas"];
type MarketParticipant = Schemas["MarketParticipantOutput"];
type BalanceGroup = Schemas["BalanceGroupOutput"];
type Identity = Pick<MarketParticipant, "organization_id" | "name">;

const participantPath = "/api/tenants/{tenant_id}/market-participant/";
const balanceGroupsPath =
    "/api/tenants/{tenant_id}/market-participant/balance-groups/";
const isoDay = /^\d{4}-\d{2}-\d{2}$/;

type PeriodDraft = {
    membership_id?: number;
    starts_on: string;
    last_day: string;
    group_name: string;
    group_code: string;
    damping_pct: string;
};

const NEW_PERIOD: PeriodDraft = {
    starts_on: "",
    last_day: "",
    group_name: "",
    group_code: "",
    damping_pct: "",
};

type IdentityDraft = {
    organization_id: string;
    name: string;
    base: Identity & { revision: number };
};

type Stored = (next: MarketParticipant) => void;

type AlertState = {
    error: unknown;
    fields: Record<string, string>;
    entries: FieldEntry[];
    changes: FieldChange[];
};

function conflictParticipant(error: unknown): MarketParticipant | null {
    if (!(error instanceof ApiError) || error.code !== "participant_changed")
        return null;
    const current = (
        error.body as { current?: Partial<MarketParticipant> } | null
    )?.current;
    return current &&
        typeof current === "object" &&
        typeof current.revision === "number"
        ? (current as MarketParticipant)
        : null;
}

function latestParticipant(
    server: MarketParticipant,
    saved: MarketParticipant | null,
): MarketParticipant {
    return saved && saved.revision > server.revision ? saved : server;
}

const optionalText = (value: string): string | null => value.trim() || null;

const decimalText = (value: string) => value.trim().replace(",", ".");

function isUnset(data: MarketParticipant) {
    return (
        data.organization_id === null &&
        data.name === null &&
        data.balance_groups.length === 0
    );
}

export function MarketParticipantSection({
    tenantId,
    today,
}: {
    tenantId: number;
    today: string;
}) {
    const t = useTranslations("MarketParticipant");
    const canManage = useCanManageWorkspace();
    const headingId = useId();
    const participant = useApiQuery(participantPath, {
        path: { tenant_id: tenantId },
    });
    const [saved, setSaved] = useState<MarketParticipant | null>(null);
    const state = resourceState(participant);
    if (
        !canManage &&
        (state.status === "loading" ||
            (state.status === "ready" && isUnset(state.data)))
    )
        return null;
    return (
        <section className="panel" aria-labelledby={headingId}>
            <h2 id={headingId}>{t("title")}</h2>
            <p className="fine">{t("sharedNote")}</p>
            <Resource resource={participant} loading={t("loading")}>
                {(server) => {
                    const data = latestParticipant(server, saved);
                    return canManage ? (
                        <ParticipantForm
                            tenantId={tenantId}
                            today={today}
                            data={data}
                            onUpdate={setSaved}
                        />
                    ) : (
                        <ParticipantFacts data={data} today={today} />
                    );
                }}
            </Resource>
        </section>
    );
}

function ParticipantFacts({
    data,
    today,
}: {
    data: MarketParticipant;
    today: string;
}) {
    const t = useTranslations("MarketParticipant");
    return (
        <>
            <dl className="capacity-layout-facts">
                <div>
                    <dt>{t("organizationId")}</dt>
                    <dd>{data.organization_id ?? t("notSet")}</dd>
                </div>
                <div>
                    <dt>{t("companyName")}</dt>
                    <dd>{data.name ?? t("notSet")}</dd>
                </div>
            </dl>
            {data.balance_groups.length > 0 && (
                <>
                    <p className="capacity-layout-sub">{t("balanceGroups")}</p>
                    <BalanceGroups groups={data.balance_groups} today={today} />
                </>
            )}
        </>
    );
}

function BalanceGroups({
    groups,
    today,
    controls,
}: {
    groups: BalanceGroup[];
    today: string;
    controls?: (group: BalanceGroup) => ReactNode;
}) {
    const t = useTranslations("MarketParticipant");
    const format = useFormat();
    return (
        <ul className="capacity-layout-list">
            {groups.map((group) => (
                <li key={group.id} className="capacity-layout">
                    <strong>
                        {balanceGroupPeriodLabel(
                            group,
                            format.longDay,
                            today,
                            t,
                        )}
                    </strong>
                    {group.group_name && ` · ${group.group_name}`}
                    {group.group_code && ` (${group.group_code})`}
                    {group.damping_pct !== null &&
                        ` · ${t("dampingValue", { value: format.recorded(Number(group.damping_pct)) })}`}
                    {controls?.(group)}
                </li>
            ))}
        </ul>
    );
}

function PeriodFields({
    draft,
    onChange,
}: {
    draft: PeriodDraft;
    onChange: (patch: Partial<PeriodDraft>) => void;
}) {
    const t = useTranslations("MarketParticipant");
    return (
        <div className="form-grid">
            <Field
                label={t("startsOn")}
                name="starts_on"
                type="date"
                required
                value={draft.starts_on}
                onChange={(e) => onChange({ starts_on: e.currentTarget.value })}
            />
            <Field
                label={t("endsBefore")}
                name="ends_before"
                type="date"
                value={draft.last_day}
                onChange={(e) => onChange({ last_day: e.currentTarget.value })}
            />
            <Field
                label={t("groupName")}
                name="group_name"
                maxLength={200}
                value={draft.group_name}
                onChange={(e) =>
                    onChange({ group_name: e.currentTarget.value })
                }
            />
            <Field
                label={t("groupCode")}
                name="group_code"
                maxLength={64}
                value={draft.group_code}
                onChange={(e) =>
                    onChange({ group_code: e.currentTarget.value })
                }
            />
            <Field
                label={t("dampingPct")}
                name="damping_pct"
                inputMode="decimal"
                value={draft.damping_pct}
                onChange={(e) =>
                    onChange({ damping_pct: e.currentTarget.value })
                }
            />
        </div>
    );
}

function ParticipantForm({
    tenantId,
    today,
    data,
    onUpdate,
}: {
    tenantId: number;
    today: string;
    data: MarketParticipant;
    onUpdate: (next: MarketParticipant) => void;
}) {
    const t = useTranslations("MarketParticipant");
    const common = useTranslations("Common");
    const format = useFormat();
    const refresh = useRefresh();
    const writeErrorMessage = useWriteErrorMessage();
    const errorTitle = useErrorTitle();
    const [identity, setIdentity] = useState<IdentityDraft | null>(null);
    const [period, setPeriod] = useState<PeriodDraft | null>(null);
    const [revoking, setRevoking] = useState<{
        id: number;
        revision: number;
    } | null>(null);
    const [sending, setSending] = useState<Submission | null>(null);
    const [alert, setAlert] = useState<AlertState | null>(null);
    const [receipt, setReceipt] = useState("");
    const form = useRef<HTMLFormElement>(null);
    const alertBox = useRef<HTMLDivElement>(null);

    const busy = sending !== null;
    const edited = identity !== null || period !== null;
    useSubmissionGuard(sending);
    useLeaveGuard(
        !busy &&
            (edited ||
                revoking !== null ||
                alert?.error instanceof UnconfirmedError),
    );
    useEffect(() => {
        if (alert) alertBox.current?.focus();
    }, [alert]);

    const path = { tenant_id: tenantId };
    const typed = {
        organization_id:
            identity?.organization_id ?? data.organization_id ?? "",
        name: identity?.name ?? data.name ?? "",
    };
    const othersChanges = identity ? identityDiff(identity.base, data) : [];

    function identityDiff(before: Identity, after: Identity): FieldChange[] {
        return (
            [
                ["organization_id", t("organizationId")],
                ["name", t("companyName")],
            ] as const
        ).flatMap(([field, label]) =>
            before[field] === after[field]
                ? []
                : [
                      {
                          field,
                          label,
                          before: before[field] ?? t("notSet"),
                          after: after[field] ?? t("notSet"),
                      },
                  ],
        );
    }

    function forget() {
        setAlert(null);
        setReceipt("");
    }

    function openPeriod(draft: PeriodDraft) {
        forget();
        setRevoking(null);
        setPeriod(draft);
    }

    function editIdentity(patch: Partial<typeof typed>) {
        setReceipt("");
        setIdentity((current) => ({
            ...typed,
            base: current?.base ?? data,
            ...patch,
        }));
    }

    function refusals() {
        const found: AlertState["fields"] = {};
        const organization = typed.organization_id.trim();
        if (organization && !/^[1-9]\d*$/.test(organization))
            found.organization_id = t("invalidOrganizationId");
        if (!period) return found;
        if (!period.starts_on) found.starts_on = t("startRequired");
        else if (
            isoDay.test(period.last_day) &&
            period.last_day < period.starts_on
        )
            found.ends_before = t("lastDayBeforeStart");
        const damping = decimalText(period.damping_pct);
        if (
            damping &&
            (!/^\d+(?:\.\d+)?$/.test(damping) || Number(damping) > 100)
        )
            found.damping_pct = t("invalidDamping");
        return found;
    }

    function saveIdentity() {
        return api.put(participantPath, {
            path,
            body: {
                expected_revision:
                    identity && othersChanges.length > 0
                        ? identity.base.revision
                        : data.revision,
                organization_id: optionalText(typed.organization_id),
                name: optionalText(typed.name),
            },
        });
    }

    function savePeriod(draft: PeriodDraft, revision: number) {
        const { membership_id } = draft;
        return api.post(balanceGroupsPath, {
            path,
            body: {
                ...(membership_id === undefined
                    ? { operation: "add" }
                    : { operation: "correct", membership_id }),
                expected_revision: revision,
                starts_on: draft.starts_on,
                ends_before: endsBeforeFromLastDay(draft.last_day),
                group_name: optionalText(draft.group_name),
                group_code: optionalText(draft.group_code),
                damping_pct: decimalText(draft.damping_pct) || null,
            },
        });
    }

    // The company's details and the period are two requests: what the first one stored leaves the
    // draft at once, so a refused period is sent again alone.
    async function save(stored: Stored) {
        let revision = data.revision;
        if (identity || !period) {
            const next = await saveIdentity();
            stored(next);
            setIdentity(null);
            revision = next.revision;
        }
        if (period) {
            stored(await savePeriod(period, revision));
            setPeriod(null);
        }
    }

    async function revoke(id: number, revision: number, stored: Stored) {
        stored(
            await api.post(balanceGroupsPath, {
                path,
                body: {
                    operation: "revoke",
                    expected_revision: revision,
                    membership_id: id,
                },
            }),
        );
        setRevoking(null);
    }

    function adopt(current: MarketParticipant) {
        onUpdate(current);
        setRevoking(null);
        setIdentity((draft) => draft && { ...draft, base: current });
        setPeriod((draft) =>
            draft?.membership_id !== undefined &&
            !current.balance_groups.some(({ id }) => id === draft.membership_id)
                ? null
                : draft,
        );
    }

    function refuse(
        error: unknown,
        fields: Record<string, string>,
        changes: FieldChange[] = [],
    ) {
        setAlert({
            error,
            fields,
            entries: fieldEntries(form.current, fields),
            changes,
        });
    }

    async function send(
        write: (stored: Stored) => Promise<void>,
        done: string,
    ) {
        if (busy) return;
        forget();
        const before = identity?.base;
        let detailsStored = false;
        const own = submission();
        setSending(own);
        try {
            await write((next) => {
                detailsStored = true;
                onUpdate(next);
            });
            own.confirm();
            setReceipt(done);
        } catch (error) {
            if (detailsStored) setReceipt(t("detailsSaved"));
            if (liftedInPlace(error)) return;
            const current = conflictParticipant(error);
            if (current) adopt(current);
            refuse(
                error,
                error instanceof ApiError ? error.fields : {},
                current && before && !detailsStored
                    ? identityDiff(before, current)
                    : [],
            );
        } finally {
            setSending(null);
            void refresh.workspace(tenantId);
        }
    }

    return (
        <form
            ref={form}
            noValidate
            onSubmit={(event) => {
                event.preventDefault();
                const refused = refusals();
                const [first] = Object.values(refused);
                if (first) {
                    setReceipt("");
                    refuse(new DisplayError(first), refused);
                } else {
                    setRevoking(null);
                    void send(save, common("saved"));
                }
            }}
        >
            {alert ? (
                <FormAlert
                    alertRef={alertBox}
                    title={errorTitle(alert.error, common("saveFailed"))}
                    message={writeErrorMessage(alert.error)}
                    entries={alert.entries}
                    onSelect={(name) => {
                        const field = form.current?.elements.namedItem(name);
                        if (field instanceof HTMLElement) field.focus();
                    }}
                >
                    {alert.changes.length > 0 && (
                        <ChangedFields changes={alert.changes} />
                    )}
                </FormAlert>
            ) : (
                othersChanges.length > 0 && (
                    <div className="notice warning" role="alert">
                        <p>{t("identityChanged")}</p>
                        <ChangedFields changes={othersChanges} />
                    </div>
                )
            )}
            <FieldErrors value={alert?.fields ?? {}}>
                <fieldset disabled={busy}>
                    <div className="form-grid">
                        <Field
                            label={t("organizationId")}
                            name="organization_id"
                            inputMode="numeric"
                            value={typed.organization_id}
                            onChange={(e) =>
                                editIdentity({
                                    organization_id: e.currentTarget.value,
                                })
                            }
                        />
                        <Field
                            label={t("companyName")}
                            name="name"
                            maxLength={200}
                            value={typed.name}
                            onChange={(e) =>
                                editIdentity({ name: e.currentTarget.value })
                            }
                        />
                    </div>
                    <h3>{t("balanceGroups")}</h3>
                    {data.balance_groups.length === 0 ? (
                        !period && (
                            <p className="fine">{t("noBalanceGroups")}</p>
                        )
                    ) : (
                        <BalanceGroups
                            groups={data.balance_groups}
                            today={today}
                            controls={(group) => (
                                <>
                                    {revoking?.id === group.id ? (
                                        <ConfirmAction
                                            label={t("confirmRevoke")}
                                            cancel={t("cancel")}
                                            confirm={t("revokePeriod")}
                                            confirming={t("revoking")}
                                            pending={busy}
                                            onCancel={() => setRevoking(null)}
                                            onConfirm={() =>
                                                void send(
                                                    (stored) =>
                                                        revoke(
                                                            revoking.id,
                                                            revoking.revision,
                                                            stored,
                                                        ),
                                                    t("revoked"),
                                                )
                                            }
                                        >
                                            <p>{t("confirmRevoke")}</p>
                                        </ConfirmAction>
                                    ) : (
                                        !period && (
                                            <div className="button-group">
                                                <button
                                                    type="button"
                                                    className="button secondary"
                                                    onClick={() =>
                                                        openPeriod({
                                                            membership_id:
                                                                group.id,
                                                            starts_on:
                                                                group.starts_on,
                                                            last_day:
                                                                lastDayFromEndsBefore(
                                                                    group.ends_before,
                                                                ),
                                                            group_name:
                                                                group.group_name ??
                                                                "",
                                                            group_code:
                                                                group.group_code ??
                                                                "",
                                                            damping_pct:
                                                                group.damping_pct ===
                                                                null
                                                                    ? ""
                                                                    : format.editableDecimal(
                                                                          Number(
                                                                              group.damping_pct,
                                                                          ),
                                                                      ),
                                                        })
                                                    }
                                                >
                                                    {t("editPeriod")}
                                                </button>
                                                <button
                                                    type="button"
                                                    className="button secondary"
                                                    onClick={() => {
                                                        forget();
                                                        setRevoking({
                                                            id: group.id,
                                                            revision:
                                                                data.revision,
                                                        });
                                                    }}
                                                >
                                                    {t("revokePeriod")}
                                                </button>
                                            </div>
                                        )
                                    )}
                                    {group.warnings.includes(
                                        "aggregator_with_balance_group",
                                    ) && (
                                        <div className="notice warning">
                                            {t("aggregatorOverlapWarning")}
                                        </div>
                                    )}
                                </>
                            )}
                        />
                    )}
                    {period ? (
                        <div className="capacity-editor">
                            <PeriodFields
                                draft={period}
                                onChange={(patch) =>
                                    setPeriod({ ...period, ...patch })
                                }
                            />
                        </div>
                    ) : (
                        <div className="form-footer">
                            <button
                                type="button"
                                className="button secondary"
                                onClick={() => openPeriod(NEW_PERIOD)}
                            >
                                {t("addPeriod")}
                            </button>
                        </div>
                    )}
                    {receipt && <Notice>{receipt}</Notice>}
                    <div className="form-footer">
                        <button type="submit" className="button">
                            {busy && !revoking
                                ? common("saving")
                                : t("saveParticipant")}
                        </button>
                        {edited && (
                            <button
                                type="button"
                                className="button secondary"
                                onClick={() => {
                                    forget();
                                    setIdentity(null);
                                    setPeriod(null);
                                }}
                            >
                                {t("cancel")}
                            </button>
                        )}
                    </div>
                </fieldset>
            </FieldErrors>
        </form>
    );
}
