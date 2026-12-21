"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api/client";
import {
    ApiError,
    DisplayError,
    UnconfirmedError,
    liftedInPlace,
} from "@/lib/api/errors";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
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
import { Notice } from "@/ui/ui";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { balanceGroupPeriodLabel } from "../balance-group-period";
import {
    endsBeforeFromLastDay,
    lastDayFromEndsBefore,
} from "./balance-group-input";

type Schemas = components["schemas"];
type MarketParticipant = Schemas["MarketParticipantOutput"];
type BalanceGroup = Schemas["BalanceGroupOutput"];

const participantPath = "/api/tenants/{tenant_id}/market-participant/";
const balanceGroupsPath =
    "/api/tenants/{tenant_id}/market-participant/balance-groups/";

type PeriodDraft = {
    mode: "add" | "correct";
    membership_id?: number;
    starts_on: string;
    last_day: string;
    group_name: string;
    group_code: string;
    damping_pct: string;
    dirty: boolean;
};

type IdentityValues = {
    organization_id: string | null;
    name: string | null;
};

type IdentityDraft = {
    organization_id: string;
    name: string;
    baseRevision: number;
    baseOrganizationId: string | null;
    baseName: string | null;
};

type AlertState = {
    error: unknown;
    fields: Record<string, string>;
    entries: FieldEntry[];
    changes: FieldChange[];
    seq: number;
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
    if (!saved) return server;
    return saved.revision > server.revision ? saved : server;
}

function optionalText(value: string): string | null {
    const trimmed = value.trim();
    return trimmed === "" ? null : trimmed;
}

function focusControl(form: HTMLFormElement | null, name: string) {
    const field = form?.elements.namedItem(name);
    const control = field instanceof RadioNodeList ? field[0] : field;
    if (control instanceof HTMLElement) control.focus();
}

export function MarketParticipantSection({ tenantId }: { tenantId: number }) {
    const t = useTranslations("MarketParticipant");
    const participant = useApiQuery(participantPath, {
        path: { tenant_id: tenantId },
    });
    const [saved, setSaved] = useState<MarketParticipant | null>(null);

    return (
        <section id="market-participant" className="panel narrow">
            <h2>{t("title")}</h2>
            <Resource resource={participant} loading={t("loading")}>
                {(server) => (
                    <ParticipantBody
                        tenantId={tenantId}
                        data={latestParticipant(server, saved)}
                        onUpdate={setSaved}
                    />
                )}
            </Resource>
        </section>
    );
}

function ParticipantBody({
    tenantId,
    data,
    onUpdate,
}: {
    tenantId: number;
    data: MarketParticipant;
    onUpdate: (next: MarketParticipant) => void;
}) {
    const t = useTranslations("MarketParticipant");
    const common = useTranslations("Common");
    const canManage = useCanManageWorkspace();
    const format = useFormat();
    const refresh = useRefresh();
    const writeErrorMessage = useWriteErrorMessage();
    const errorTitle = useErrorTitle();

    const [identityDraft, setIdentityDraft] = useState<IdentityDraft | null>(
        null,
    );
    const [identitySub, setIdentitySub] = useState<Submission | null>(null);
    const [identityAlert, setIdentityAlert] = useState<AlertState | null>(null);
    const [identitySaved, setIdentitySaved] = useState(false);

    const [periodDraft, setPeriodDraft] = useState<PeriodDraft | null>(null);
    const [periodSub, setPeriodSub] = useState<Submission | null>(null);
    const [periodAlert, setPeriodAlert] = useState<AlertState | null>(null);
    const [revoking, setRevoking] = useState<{
        id: number;
        revision: number;
    } | null>(null);
    const [periodNotice, setPeriodNotice] = useState<string>("");

    const identityFormRef = useRef<HTMLFormElement>(null);
    const identityAlertRef = useRef<HTMLDivElement>(null);
    const periodFormRef = useRef<HTMLFormElement>(null);
    const periodAlertRef = useRef<HTMLDivElement>(null);
    const alertSeq = useRef(0);

    const today = plantDay("Europe/Istanbul");
    const orgIdValue = identityDraft
        ? identityDraft.organization_id
        : (data.organization_id ?? "");
    const nameValue = identityDraft ? identityDraft.name : (data.name ?? "");
    const identityDirty = identityDraft !== null;

    const savingIdentity = identitySub !== null;
    const savingPeriod = periodSub !== null;
    useSubmissionGuard(identitySub ?? periodSub);
    useLeaveGuard(
        !savingIdentity &&
            !savingPeriod &&
            (identityDirty ||
                periodDraft !== null ||
                revoking !== null ||
                identityAlert?.error instanceof UnconfirmedError ||
                periodAlert?.error instanceof UnconfirmedError),
    );

    useEffect(() => {
        if (identityAlert) identityAlertRef.current?.focus();
    }, [identityAlert]);
    useEffect(() => {
        if (periodAlert) periodAlertRef.current?.focus();
    }, [periodAlert]);

    function editableDecimal(value: string | null): string {
        return value === null ? "" : format.editableDecimal(Number(value));
    }

    function periodFromGroup(bg: BalanceGroup): PeriodDraft {
        return {
            mode: "correct",
            membership_id: bg.id,
            starts_on: bg.starts_on,
            last_day: lastDayFromEndsBefore(bg.ends_before),
            group_name: bg.group_name ?? "",
            group_code: bg.group_code ?? "",
            damping_pct: editableDecimal(bg.damping_pct),
            dirty: false,
        };
    }

    function editIdentity(
        patch: Partial<Pick<IdentityDraft, "organization_id" | "name">>,
    ) {
        setIdentitySaved(false);
        setIdentityDraft((current) => ({
            organization_id: current
                ? current.organization_id
                : (data.organization_id ?? ""),
            name: current ? current.name : (data.name ?? ""),
            baseRevision: current ? current.baseRevision : data.revision,
            baseOrganizationId: current
                ? current.baseOrganizationId
                : data.organization_id,
            baseName: current ? current.baseName : data.name,
            ...patch,
        }));
    }

    function identityDiff(
        prev: IdentityValues,
        next: IdentityValues,
    ): FieldChange[] {
        const changes: FieldChange[] = [];
        if (prev.organization_id !== next.organization_id) {
            changes.push({
                field: "organization_id",
                label: t("organizationId"),
                before: prev.organization_id ?? t("notSet"),
                after: next.organization_id ?? t("notSet"),
            });
        }
        if (prev.name !== next.name) {
            changes.push({
                field: "name",
                label: t("companyName"),
                before: prev.name ?? t("notSet"),
                after: next.name ?? t("notSet"),
            });
        }
        return changes;
    }

    const liveIdentityChanges = identityDraft
        ? identityDiff(
              {
                  organization_id: identityDraft.baseOrganizationId,
                  name: identityDraft.baseName,
              },
              data,
          )
        : [];

    function makeAlert(
        form: HTMLFormElement | null,
        error: unknown,
        fields: Record<string, string>,
        changes: FieldChange[] = [],
    ): AlertState {
        return {
            error,
            fields,
            entries: fieldEntries(form, fields),
            changes,
            seq: ++alertSeq.current,
        };
    }

    async function saveIdentity(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (savingIdentity) return;
        setIdentityAlert(null);
        setIdentitySaved(false);
        const rawOrg = orgIdValue.trim();
        let orgId: string | null = null;
        if (rawOrg !== "") {
            if (!/^[1-9]\d*$/.test(rawOrg)) {
                const message = t("invalidOrganizationId");
                setIdentityAlert(
                    makeAlert(
                        identityFormRef.current,
                        new DisplayError(message),
                        { organization_id: message },
                    ),
                );
                return;
            }
            orgId = rawOrg;
        }
        const expectedRevision =
            liveIdentityChanges.length > 0 && identityDraft
                ? identityDraft.baseRevision
                : data.revision;
        const baseForDiff: IdentityValues = identityDraft
            ? {
                  organization_id: identityDraft.baseOrganizationId,
                  name: identityDraft.baseName,
              }
            : data;
        const own = submission();
        setIdentitySub(own);
        try {
            const next = await api.put(participantPath, {
                path: { tenant_id: tenantId },
                body: {
                    expected_revision: expectedRevision,
                    organization_id: orgId,
                    name: optionalText(nameValue),
                },
            });
            own.confirm();
            onUpdate(next);
            setIdentityDraft(null);
            setIdentitySaved(true);
            void refresh.workspace(tenantId);
        } catch (caught) {
            if (liftedInPlace(caught)) return;
            const current = conflictParticipant(caught);
            const changes = current ? identityDiff(baseForDiff, current) : [];
            if (current) {
                onUpdate(current);
                setIdentityDraft((draft) =>
                    draft
                        ? {
                              ...draft,
                              baseRevision: current.revision,
                              baseOrganizationId: current.organization_id,
                              baseName: current.name,
                          }
                        : null,
                );
                void refresh.workspace(tenantId);
            }
            const fields = caught instanceof ApiError ? caught.fields : {};
            setIdentityAlert(
                makeAlert(identityFormRef.current, caught, fields, changes),
            );
        } finally {
            setIdentitySub(null);
        }
    }

    async function savePeriod(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (!periodDraft || savingPeriod) return;
        setPeriodAlert(null);
        setPeriodNotice("");
        const startsOn = periodDraft.starts_on.trim();
        const lastDay = periodDraft.last_day.trim();
        if (
            /^\d{4}-\d{2}-\d{2}$/.test(startsOn) &&
            /^\d{4}-\d{2}-\d{2}$/.test(lastDay) &&
            lastDay < startsOn
        ) {
            const message = t("lastDayBeforeStart");
            setPeriodAlert(
                makeAlert(periodFormRef.current, new DisplayError(message), {
                    ends_before: message,
                }),
            );
            return;
        }
        const rawDamping = periodDraft.damping_pct.trim().replace(",", ".");
        let damping: string | null = null;
        if (rawDamping !== "") {
            const numeric = Number(rawDamping);
            if (
                !/^\d+(?:\.\d+)?$/.test(rawDamping) ||
                numeric < 0 ||
                numeric > 100
            ) {
                const message = t("invalidDamping");
                setPeriodAlert(
                    makeAlert(
                        periodFormRef.current,
                        new DisplayError(message),
                        {
                            damping_pct: message,
                        },
                    ),
                );
                return;
            }
            damping = rawDamping;
        }
        const own = submission();
        setPeriodSub(own);
        try {
            const next = await api.post(balanceGroupsPath, {
                path: { tenant_id: tenantId },
                body: {
                    operation: periodDraft.mode,
                    expected_revision: data.revision,
                    ...(periodDraft.mode === "correct" &&
                    periodDraft.membership_id !== undefined
                        ? { membership_id: periodDraft.membership_id }
                        : {}),
                    starts_on: periodDraft.starts_on,
                    ends_before: endsBeforeFromLastDay(periodDraft.last_day),
                    group_name: optionalText(periodDraft.group_name),
                    group_code: optionalText(periodDraft.group_code),
                    damping_pct: damping,
                },
            });
            own.confirm();
            onUpdate(next);
            setPeriodDraft(null);
            setPeriodNotice(common("saved"));
            void refresh.workspace(tenantId);
        } catch (caught) {
            if (liftedInPlace(caught)) return;
            const current = conflictParticipant(caught);
            if (current) {
                onUpdate(current);
                void refresh.workspace(tenantId);
                if (
                    periodDraft.mode === "correct" &&
                    periodDraft.membership_id !== undefined &&
                    !current.balance_groups.some(
                        (bg) => bg.id === periodDraft.membership_id,
                    )
                ) {
                    setPeriodDraft(null);
                }
            }
            const fields = caught instanceof ApiError ? caught.fields : {};
            setPeriodAlert(makeAlert(periodFormRef.current, caught, fields));
        } finally {
            setPeriodSub(null);
        }
    }

    async function revokePeriod() {
        if (!revoking || savingPeriod) return;
        const own = submission();
        setPeriodSub(own);
        setPeriodAlert(null);
        setPeriodNotice("");
        try {
            const next = await api.post(balanceGroupsPath, {
                path: { tenant_id: tenantId },
                body: {
                    operation: "revoke",
                    expected_revision: revoking.revision,
                    membership_id: revoking.id,
                },
            });
            own.confirm();
            onUpdate(next);
            setRevoking(null);
            setPeriodNotice(t("revoked"));
            void refresh.workspace(tenantId);
        } catch (caught) {
            if (liftedInPlace(caught)) return;
            const current = conflictParticipant(caught);
            if (current) {
                onUpdate(current);
                setRevoking(null);
                void refresh.workspace(tenantId);
            }
            setPeriodAlert(makeAlert(null, caught, {}));
        } finally {
            setPeriodSub(null);
        }
    }

    function updateDraft(patch: Partial<PeriodDraft>) {
        setPeriodDraft((current) =>
            current ? { ...current, ...patch, dirty: true } : current,
        );
    }

    const identityFields = identityAlert?.fields ?? {};
    const periodFields = periodAlert?.fields ?? {};

    return (
        <>
            {canManage ? (
                <form
                    ref={identityFormRef}
                    onSubmit={(event) => void saveIdentity(event)}
                    noValidate
                >
                    {identityAlert ? (
                        <FormAlert
                            alertRef={identityAlertRef}
                            title={errorTitle(
                                identityAlert.error,
                                common("saveFailed"),
                            )}
                            message={writeErrorMessage(identityAlert.error)}
                            entries={identityAlert.entries}
                            onSelect={(name) =>
                                focusControl(identityFormRef.current, name)
                            }
                        >
                            {identityAlert.changes.length > 0 && (
                                <ChangedFields
                                    changes={identityAlert.changes}
                                />
                            )}
                        </FormAlert>
                    ) : (
                        liveIdentityChanges.length > 0 && (
                            <div className="notice warning" role="alert">
                                <p>{t("identityChanged")}</p>
                                <ChangedFields changes={liveIdentityChanges} />
                            </div>
                        )
                    )}
                    <FieldErrors value={identityFields}>
                        <fieldset disabled={savingIdentity}>
                            <div className="form-grid">
                                <Field
                                    label={t("organizationId")}
                                    name="organization_id"
                                    inputMode="numeric"
                                    value={orgIdValue}
                                    onChange={(e) =>
                                        editIdentity({
                                            organization_id:
                                                e.currentTarget.value,
                                        })
                                    }
                                />
                                <Field
                                    label={t("companyName")}
                                    name="name"
                                    maxLength={200}
                                    value={nameValue}
                                    onChange={(e) =>
                                        editIdentity({
                                            name: e.currentTarget.value,
                                        })
                                    }
                                />
                            </div>
                            {identitySaved && (
                                <Notice>{common("saved")}</Notice>
                            )}
                            <div className="form-footer">
                                {identityDirty && (
                                    <button
                                        type="button"
                                        className="button secondary"
                                        onClick={() => {
                                            setIdentityDraft(null);
                                            setIdentityAlert(null);
                                            setIdentitySaved(false);
                                        }}
                                    >
                                        {t("discard")}
                                    </button>
                                )}
                                <button type="submit" className="button">
                                    {savingIdentity
                                        ? common("saving")
                                        : t("saveParticipant")}
                                </button>
                            </div>
                        </fieldset>
                    </FieldErrors>
                </form>
            ) : (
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
            )}

            <div
                className="capacity-layout-group"
                style={{
                    marginTop: "var(--space-5)",
                    paddingTop: "var(--space-4)",
                    borderTop: "1px solid var(--neutral-133)",
                }}
            >
                <div className="section-heading">
                    <h3>{t("balanceGroups")}</h3>
                    {canManage && !periodDraft && (
                        <button
                            type="button"
                            className="button secondary"
                            onClick={() => {
                                setPeriodAlert(null);
                                setPeriodNotice("");
                                setPeriodDraft({
                                    mode: "add",
                                    starts_on: "",
                                    last_day: "",
                                    group_name: "",
                                    group_code: "",
                                    damping_pct: "",
                                    dirty: false,
                                });
                            }}
                        >
                            {t("addPeriod")}
                        </button>
                    )}
                </div>
                {periodNotice && <Notice>{periodNotice}</Notice>}
                {periodAlert && !periodDraft && (
                    <FormAlert
                        alertRef={periodAlertRef}
                        title={errorTitle(
                            periodAlert.error,
                            common("saveFailed"),
                        )}
                        message={writeErrorMessage(periodAlert.error)}
                    />
                )}
                {periodDraft && canManage && (
                    <form
                        ref={periodFormRef}
                        className="capacity-editor"
                        onSubmit={(event) => void savePeriod(event)}
                        noValidate
                    >
                        {periodAlert && (
                            <FormAlert
                                alertRef={periodAlertRef}
                                title={errorTitle(
                                    periodAlert.error,
                                    common("saveFailed"),
                                )}
                                message={writeErrorMessage(periodAlert.error)}
                                entries={periodAlert.entries}
                                onSelect={(name) =>
                                    focusControl(periodFormRef.current, name)
                                }
                            >
                                {periodAlert.changes.length > 0 && (
                                    <ChangedFields
                                        changes={periodAlert.changes}
                                    />
                                )}
                            </FormAlert>
                        )}
                        <FieldErrors value={periodFields}>
                            <fieldset disabled={savingPeriod}>
                                <div className="form-grid">
                                    <Field
                                        label={t("startsOn")}
                                        name="starts_on"
                                        type="date"
                                        required
                                        value={periodDraft.starts_on}
                                        onChange={(e) =>
                                            updateDraft({
                                                starts_on:
                                                    e.currentTarget.value,
                                            })
                                        }
                                    />
                                    <Field
                                        label={t("endsBefore")}
                                        name="ends_before"
                                        type="date"
                                        value={periodDraft.last_day}
                                        onChange={(e) =>
                                            updateDraft({
                                                last_day: e.currentTarget.value,
                                            })
                                        }
                                    />
                                    <Field
                                        label={t("groupName")}
                                        name="group_name"
                                        maxLength={200}
                                        value={periodDraft.group_name}
                                        onChange={(e) =>
                                            updateDraft({
                                                group_name:
                                                    e.currentTarget.value,
                                            })
                                        }
                                    />
                                    <Field
                                        label={t("groupCode")}
                                        name="group_code"
                                        maxLength={64}
                                        value={periodDraft.group_code}
                                        onChange={(e) =>
                                            updateDraft({
                                                group_code:
                                                    e.currentTarget.value,
                                            })
                                        }
                                    />
                                    <Field
                                        label={t("dampingPct")}
                                        name="damping_pct"
                                        inputMode="decimal"
                                        value={periodDraft.damping_pct}
                                        onChange={(e) =>
                                            updateDraft({
                                                damping_pct:
                                                    e.currentTarget.value,
                                            })
                                        }
                                    />
                                </div>
                                <div className="form-footer">
                                    <button
                                        type="button"
                                        className="button secondary"
                                        onClick={() => {
                                            setPeriodDraft(null);
                                            setPeriodAlert(null);
                                        }}
                                    >
                                        {t("cancel")}
                                    </button>
                                    <button type="submit" className="button">
                                        {savingPeriod
                                            ? common("saving")
                                            : t("savePeriod")}
                                    </button>
                                </div>
                            </fieldset>
                        </FieldErrors>
                    </form>
                )}
                {data.balance_groups.length === 0 ? (
                    <p className="fine">{t("noBalanceGroups")}</p>
                ) : (
                    <ul className="capacity-layout-list">
                        {data.balance_groups.map((bg) => (
                            <li key={bg.id} className="capacity-layout">
                                <div className="section-heading">
                                    <div>
                                        <strong>
                                            {balanceGroupPeriodLabel(
                                                bg,
                                                format.longDay,
                                                today,
                                                t,
                                            )}
                                        </strong>
                                        {bg.group_name
                                            ? ` · ${bg.group_name}`
                                            : ""}
                                        {bg.group_code
                                            ? ` (${bg.group_code})`
                                            : ""}
                                        {bg.damping_pct !== null
                                            ? ` · ${t("dampingValue", { value: format.recorded(Number(bg.damping_pct)) })}`
                                            : ""}
                                    </div>
                                    {canManage &&
                                        !periodDraft &&
                                        revoking?.id !== bg.id && (
                                            <div className="button-group">
                                                <button
                                                    type="button"
                                                    className="button secondary"
                                                    onClick={() => {
                                                        setPeriodAlert(null);
                                                        setPeriodNotice("");
                                                        setPeriodDraft(
                                                            periodFromGroup(bg),
                                                        );
                                                    }}
                                                >
                                                    {t("editPeriod")}
                                                </button>
                                                <button
                                                    type="button"
                                                    className="button secondary"
                                                    onClick={() => {
                                                        setPeriodAlert(null);
                                                        setRevoking({
                                                            id: bg.id,
                                                            revision:
                                                                data.revision,
                                                        });
                                                    }}
                                                >
                                                    {t("revokePeriod")}
                                                </button>
                                            </div>
                                        )}
                                </div>
                                {revoking?.id === bg.id && (
                                    <ConfirmAction
                                        label={t("confirmRevoke")}
                                        cancel={t("cancel")}
                                        confirm={t("revokePeriod")}
                                        confirming={t("revoking")}
                                        pending={savingPeriod}
                                        onCancel={() => setRevoking(null)}
                                        onConfirm={() => void revokePeriod()}
                                    >
                                        <p>{t("confirmRevoke")}</p>
                                    </ConfirmAction>
                                )}
                                {bg.warnings.includes(
                                    "aggregator_with_balance_group",
                                ) && (
                                    <div className="notice warning">
                                        {t("aggregatorOverlapWarning")}
                                    </div>
                                )}
                            </li>
                        ))}
                    </ul>
                )}
            </div>
        </>
    );
}
