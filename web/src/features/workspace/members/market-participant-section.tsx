"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError, liftedInPlace } from "@/lib/api/errors";
import { useApiQuery, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { ConfirmAction } from "@/ui/action";
import { Field, FieldErrors, useWriteErrorMessage } from "@/ui/form";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";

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
    ends_before: string;
    group_name: string;
    group_code: string;
    damping_pct: string;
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

export function MarketParticipantSection({ tenantId }: { tenantId: number }) {
    const t = useTranslations("MarketParticipant");
    const participant = useApiQuery(participantPath, {
        path: { tenant_id: tenantId },
    });
    const [saved, setSaved] = useState<MarketParticipant | null>(null);

    return (
        <section id="market-participant" className="panel narrow">
            <h2>{t("title")}</h2>
            <p className="fine">{t("sharedNote")}</p>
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
    const label = useLabel();
    const refresh = useRefresh();
    const writeErrorMessage = useWriteErrorMessage();

    const [identity, setIdentity] = useState(() => ({
        base: data.revision,
        organization_id:
            data.organization_id === null ? "" : String(data.organization_id),
        name: data.name ?? "",
    }));
    if (identity.base !== data.revision) {
        setIdentity({
            base: data.revision,
            organization_id:
                data.organization_id === null
                    ? ""
                    : String(data.organization_id),
            name: data.name ?? "",
        });
    }
    const [savingIdentity, setSavingIdentity] = useState(false);
    const [identityError, setIdentityError] = useState<unknown>(null);
    const [identityFields, setIdentityFields] = useState<
        Record<string, string>
    >({});
    const [identitySaved, setIdentitySaved] = useState(false);

    const [periodDraft, setPeriodDraft] = useState<PeriodDraft | null>(null);
    const [savingPeriod, setSavingPeriod] = useState(false);
    const [periodError, setPeriodError] = useState<unknown>(null);
    const [periodFields, setPeriodFields] = useState<Record<string, string>>(
        {},
    );
    const [revokingId, setRevokingId] = useState<number | null>(null);
    const [periodNotice, setPeriodNotice] = useState<string>("");

    async function saveIdentity(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (savingIdentity) return;
        setSavingIdentity(true);
        setIdentityError(null);
        setIdentityFields({});
        setIdentitySaved(false);
        try {
            const rawOrg = identity.organization_id.trim();
            let orgId: number | null = null;
            if (rawOrg !== "") {
                if (!/^[1-9]\d*$/.test(rawOrg))
                    throw new DisplayError(t("invalidOrganizationId"));
                orgId = Number(rawOrg);
            }
            const next = await api.put(participantPath, {
                path: { tenant_id: tenantId },
                body: {
                    expected_revision: data.revision,
                    organization_id: orgId,
                    name: optionalText(identity.name),
                },
            });
            onUpdate(next);
            setIdentitySaved(true);
            void refresh.workspace(tenantId);
        } catch (caught) {
            if (liftedInPlace(caught)) return;
            const current = conflictParticipant(caught);
            if (current) {
                onUpdate(current);
                void refresh.workspace(tenantId);
            }
            if (caught instanceof ApiError) setIdentityFields(caught.fields);
            setIdentityError(caught);
        } finally {
            setSavingIdentity(false);
        }
    }

    async function savePeriod(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (!periodDraft || savingPeriod) return;
        setSavingPeriod(true);
        setPeriodError(null);
        setPeriodFields({});
        setPeriodNotice("");
        try {
            const rawDamping = periodDraft.damping_pct.trim().replace(",", ".");
            let damping: string | null = null;
            if (rawDamping !== "") {
                if (!/^\d+(?:\.\d+)?$/.test(rawDamping))
                    throw new DisplayError(t("invalidDamping"));
                const numeric = Number(rawDamping);
                if (numeric < 0 || numeric > 100)
                    throw new DisplayError(t("invalidDamping"));
                damping = rawDamping;
            }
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
                    ends_before: optionalText(periodDraft.ends_before),
                    group_name: optionalText(periodDraft.group_name),
                    group_code: optionalText(periodDraft.group_code),
                    damping_pct: damping,
                },
            });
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
            }
            if (caught instanceof ApiError) setPeriodFields(caught.fields);
            setPeriodError(caught);
        } finally {
            setSavingPeriod(false);
        }
    }

    async function revokePeriod(bg: BalanceGroup) {
        if (savingPeriod) return;
        setSavingPeriod(true);
        setPeriodError(null);
        setPeriodNotice("");
        try {
            const next = await api.post(balanceGroupsPath, {
                path: { tenant_id: tenantId },
                body: {
                    operation: "revoke",
                    expected_revision: data.revision,
                    membership_id: bg.id,
                },
            });
            onUpdate(next);
            setRevokingId(null);
            setPeriodNotice(t("revoked"));
            void refresh.workspace(tenantId);
        } catch (caught) {
            if (liftedInPlace(caught)) return;
            const current = conflictParticipant(caught);
            if (current) {
                onUpdate(current);
                void refresh.workspace(tenantId);
            }
            setPeriodError(caught);
        } finally {
            setSavingPeriod(false);
        }
    }

    return (
        <>
            {canManage ? (
                <form onSubmit={(event) => void saveIdentity(event)} noValidate>
                    <FieldErrors value={identityFields}>
                        <fieldset disabled={savingIdentity}>
                            <div className="form-grid">
                                <Field
                                    label={t("organizationId")}
                                    name="organization_id"
                                    inputMode="numeric"
                                    value={identity.organization_id}
                                    onChange={(e) =>
                                        setIdentity({
                                            ...identity,
                                            organization_id:
                                                e.currentTarget.value,
                                        })
                                    }
                                />
                                <Field
                                    label={t("companyName")}
                                    name="name"
                                    maxLength={200}
                                    value={identity.name}
                                    onChange={(e) =>
                                        setIdentity({
                                            ...identity,
                                            name: e.currentTarget.value,
                                        })
                                    }
                                />
                            </div>
                            {identitySaved && (
                                <Notice>{common("saved")}</Notice>
                            )}
                            {identityError !== null && (
                                <Notice error>
                                    {writeErrorMessage(identityError)}
                                </Notice>
                            )}
                            <div className="form-footer">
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
                        <dd>
                            {data.organization_id !== null
                                ? String(data.organization_id)
                                : t("notSet")}
                        </dd>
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
                                setPeriodError(null);
                                setPeriodFields({});
                                setPeriodNotice("");
                                setPeriodDraft({
                                    mode: "add",
                                    starts_on: "",
                                    ends_before: "",
                                    group_name: "",
                                    group_code: "",
                                    damping_pct: "",
                                });
                            }}
                        >
                            {t("addPeriod")}
                        </button>
                    )}
                </div>
                {periodNotice && <Notice>{periodNotice}</Notice>}
                {periodError !== null && !periodDraft && (
                    <Notice error>{writeErrorMessage(periodError)}</Notice>
                )}
                {periodDraft && canManage && (
                    <form
                        className="capacity-editor"
                        onSubmit={(event) => void savePeriod(event)}
                        noValidate
                    >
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
                                            setPeriodDraft({
                                                ...periodDraft,
                                                starts_on:
                                                    e.currentTarget.value,
                                            })
                                        }
                                    />
                                    <Field
                                        label={t("endsBefore")}
                                        name="ends_before"
                                        type="date"
                                        value={periodDraft.ends_before}
                                        onChange={(e) =>
                                            setPeriodDraft({
                                                ...periodDraft,
                                                ends_before:
                                                    e.currentTarget.value,
                                            })
                                        }
                                    />
                                    <Field
                                        label={t("groupName")}
                                        name="group_name"
                                        maxLength={200}
                                        value={periodDraft.group_name}
                                        onChange={(e) =>
                                            setPeriodDraft({
                                                ...periodDraft,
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
                                            setPeriodDraft({
                                                ...periodDraft,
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
                                            setPeriodDraft({
                                                ...periodDraft,
                                                damping_pct:
                                                    e.currentTarget.value,
                                            })
                                        }
                                    />
                                </div>
                                {periodError !== null && (
                                    <Notice error>
                                        {writeErrorMessage(periodError)}
                                    </Notice>
                                )}
                                <div className="form-footer">
                                    <button
                                        type="button"
                                        className="button secondary"
                                        onClick={() => {
                                            setPeriodDraft(null);
                                            setPeriodError(null);
                                            setPeriodFields({});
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
                                            {bg.ends_before
                                                ? t("periodRange", {
                                                      start: format.longDay(
                                                          bg.starts_on,
                                                      ),
                                                      end: format.longDay(
                                                          bg.ends_before,
                                                      ),
                                                  })
                                                : t("periodOngoing", {
                                                      start: format.longDay(
                                                          bg.starts_on,
                                                      ),
                                                  })}
                                        </strong>
                                        {bg.group_name
                                            ? ` · ${bg.group_name}`
                                            : ""}
                                        {bg.group_code
                                            ? ` (${bg.group_code})`
                                            : ""}
                                        {bg.damping_pct !== null
                                            ? ` · ${t("percent", { value: format.recorded(Number(bg.damping_pct)) })}`
                                            : ""}
                                    </div>
                                    {canManage &&
                                        !periodDraft &&
                                        revokingId !== bg.id && (
                                            <div className="button-group">
                                                <button
                                                    type="button"
                                                    className="button secondary"
                                                    onClick={() => {
                                                        setPeriodError(null);
                                                        setPeriodFields({});
                                                        setPeriodNotice("");
                                                        setPeriodDraft({
                                                            mode: "correct",
                                                            membership_id:
                                                                bg.id,
                                                            starts_on:
                                                                bg.starts_on,
                                                            ends_before:
                                                                bg.ends_before ??
                                                                "",
                                                            group_name:
                                                                bg.group_name ??
                                                                "",
                                                            group_code:
                                                                bg.group_code ??
                                                                "",
                                                            damping_pct:
                                                                bg.damping_pct ??
                                                                "",
                                                        });
                                                    }}
                                                >
                                                    {t("editPeriod")}
                                                </button>
                                                <button
                                                    type="button"
                                                    className="button secondary"
                                                    onClick={() => {
                                                        setPeriodError(null);
                                                        setRevokingId(bg.id);
                                                    }}
                                                >
                                                    {t("revokePeriod")}
                                                </button>
                                            </div>
                                        )}
                                </div>
                                {revokingId === bg.id && (
                                    <ConfirmAction
                                        label={t("confirmRevoke")}
                                        cancel={t("cancel")}
                                        confirm={t("revokePeriod")}
                                        confirming={t("revoking")}
                                        pending={savingPeriod}
                                        onCancel={() => setRevokingId(null)}
                                        onConfirm={() => void revokePeriod(bg)}
                                    >
                                        <p>{t("confirmRevoke")}</p>
                                    </ConfirmAction>
                                )}
                                {bg.warnings.map((warning) => (
                                    <Notice key={warning}>
                                        {label("RegimeWarning", warning)}
                                    </Notice>
                                ))}
                            </li>
                        ))}
                    </ul>
                )}
            </div>
        </>
    );
}
