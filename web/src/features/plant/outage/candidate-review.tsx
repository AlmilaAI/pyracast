"use client";
import { useLocale, useTranslations } from "next-intl";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError, UnconfirmedError } from "@/lib/api/errors";
import {
    ambiguousThousandsDot,
    type ThousandsDotIssue,
} from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import {
    ActionForm,
    formText,
    Select,
    TextAreaField,
    type Submitted,
} from "@/ui/form";
import { usePlantUnits, type DisplayUnits } from "@/ui/plant-units";
import { thousandsDotText } from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import type { OutageRow } from "./model";
import {
    OutageFields,
    outageValues,
    useHeldFocus,
    type Ceilings,
} from "./outage-editor";

type Candidate = components["schemas"]["OutageCandidate"];
type Decision = "confirm" | "link" | "reject";
type Change =
    | { decision: "confirm"; values: components["schemas"]["IncidentInput"] }
    | { decision: "link"; incident_id: number }
    | { decision: "reject"; reason: string };

function sendDecision(scope: PlantScope, candidate: Candidate, change: Change) {
    const path = { ...scope, candidate_id: candidate.id };
    const expected_revision = candidate.revision;
    switch (change.decision) {
        case "confirm":
            return api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outage-candidates/{candidate_id}/confirm/",
                { path, body: { ...change.values, expected_revision } },
            );
        case "link":
            return api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outage-candidates/{candidate_id}/link/",
                {
                    path,
                    body: {
                        expected_revision,
                        incident_id: change.incident_id,
                    },
                },
            );
        case "reject":
            return api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outage-candidates/{candidate_id}/reject/",
                { path, body: { expected_revision, reason: change.reason } },
            );
    }
}

// Not found means a candidate no longer listed or a cancelled outage; reloading both tells which.
function notFound(error: unknown) {
    return error instanceof ApiError && error.code === "not_found";
}

function currentCandidate(error: unknown, id: number): Candidate | null {
    if (
        !(error instanceof ApiError) ||
        error.code !== "outage_candidate_changed"
    )
        return null;
    const { body } = error;
    if (!body || typeof body !== "object" || !("current" in body)) return null;
    const current = body.current;
    if (
        !current ||
        typeof current !== "object" ||
        !("id" in current) ||
        current.id !== id
    )
        return null;
    return current as Candidate;
}

function linkable(candidate: Candidate, outages: readonly OutageRow[]) {
    const start = Date.parse(candidate.starts_at);
    const through = Date.parse(candidate.observed_through);
    return outages.filter(
        (outage) =>
            outage.status !== "cancelled" &&
            Date.parse(outage.starts_at) < through &&
            (!outage.ends_at || Date.parse(outage.ends_at) > start),
    );
}

export function CandidateReview({
    candidate,
    scope,
    timezone,
    outages,
    ceilings,
    permitted,
    onClose,
    onCurrent,
    onReload,
    onSaved,
}: {
    candidate: Candidate;
    scope: PlantScope;
    timezone: string;
    outages?: readonly OutageRow[];
    ceilings?: Ceilings;
    permitted: boolean;
    onClose: () => void;
    onCurrent: (candidate: Candidate) => void;
    onReload: () => Promise<unknown>;
    onSaved: (candidate: Candidate) => Promise<unknown>;
}) {
    const t = useTranslations("OutageCandidates");
    const outagesText = useTranslations("Outages");
    const configText = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const liveUnits = usePlantUnits();
    const headingId = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    const close = useRef<HTMLButtonElement>(null);
    const decisionForm = useRef<HTMLDivElement>(null);
    const back = useRef<HTMLButtonElement>(null);
    const options = linkable(candidate, outages ?? []);
    const actions = (["confirm", "link", "reject"] as const).filter(
        (action) => action !== "link" || options.length > 0,
    );
    const restoreLinkFocus = useCallback((button: HTMLButtonElement | null) => {
        if (!button) return;
        return () => {
            if (document.activeElement === button) heading.current?.focus();
        };
    }, []);
    const [entry, setEntry] = useState<{
        decision: Decision;
        candidate: Candidate;
        inputUnits: DisplayUnits;
    }>();
    const [confirmedDecimal, setConfirmedDecimal] = useState<string | null>(
        null,
    );
    const [dotIssue, setDotIssue] = useState<ThousandsDotIssue | null>(null);
    const [revision, setRevision] = useState(candidate.revision);
    const [busy, setBusy] = useState(false);
    const decision = entry?.decision;
    const settled = candidate.review_status !== "pending";
    const changed = revision !== candidate.revision;
    const usable = permitted && !settled;
    const emptyLink = decision === "link" && options.length === 0;
    const outageNotice =
        usable && (emptyLink || (!entry && !outages))
            ? t(outages ? "noMatchingOutages" : "outagesUnavailable")
            : null;
    useHeldFocus(emptyLink && !busy ? outageNotice : null, decisionForm, back);
    useEffect(() => {
        heading.current?.focus();
    }, [decision]);
    useEffect(() => {
        const active = document.activeElement;
        if (!usable && (active === document.body || active === heading.current))
            close.current?.focus();
    }, [usable]);

    async function submit(data: FormData): Promise<Submitted> {
        if (!decision || !usable || changed) return;
        let change: Change;
        switch (decision) {
            case "confirm": {
                if (data.get("effect") === "reduced_capacity") {
                    const dot = ambiguousThousandsDot(
                        formText(data, "available_dc_mw"),
                        entry.inputUnits.scale,
                        "",
                        confirmedDecimal,
                        locale,
                    );
                    if (dot) {
                        setDotIssue(dot);
                        throw new DisplayError(
                            thousandsDotText(
                                dot,
                                entry.inputUnits.dc_power,
                                format,
                                configText,
                            ),
                        );
                    }
                }
                setDotIssue(null);
                change = {
                    decision,
                    values: outageValues(
                        data,
                        timezone,
                        outagesText,
                        entry.inputUnits.scale,
                    ),
                };
                break;
            }
            case "link": {
                const outage = options.find(
                    (row) => String(row.id) === data.get("incident_id"),
                );
                if (!outage) throw new DisplayError(t("chooseOutage"));
                change = { decision, incident_id: outage.id };
                break;
            }
            case "reject":
                change = { decision, reason: formText(data, "reason").trim() };
                break;
        }
        setBusy(true);
        try {
            const saved = await sendDecision(scope, candidate, change);
            return async () => {
                try {
                    await onSaved(saved);
                } finally {
                    setBusy(false);
                }
            };
        } catch (error) {
            setBusy(false);
            const current = currentCandidate(error, candidate.id);
            if (current) onCurrent(current);
            if (current || notFound(error) || error instanceof UnconfirmedError)
                void onReload().catch(() => {});
            throw error;
        }
    }

    return (
        <section className="candidate-review" aria-labelledby={headingId}>
            <h5 id={headingId} ref={heading} tabIndex={-1}>
                {decision ? t(`actions.${decision}`) : t("reviewCandidate")}
            </h5>
            {settled ? (
                <Notice>{t(`decisions.${candidate.review_status}`)}</Notice>
            ) : !permitted ? (
                <Notice>{t("permissionChanged")}</Notice>
            ) : changed ? (
                <div className="notice" role="status">
                    <p>{t("updatedEvidence")}</p>
                    <button
                        className="button secondary"
                        type="button"
                        disabled={busy}
                        onClick={() => setRevision(candidate.revision)}
                    >
                        {t("acceptEvidence")}
                    </button>
                </div>
            ) : null}
            {!entry && usable && (
                <div className="button-group">
                    {actions.map((action) => (
                        <button
                            className="button secondary"
                            type="button"
                            key={action}
                            ref={
                                action === "link" ? restoreLinkFocus : undefined
                            }
                            disabled={
                                changed || (action === "confirm" && !ceilings)
                            }
                            onClick={() => {
                                setConfirmedDecimal(null);
                                setDotIssue(null);
                                setEntry({
                                    decision: action,
                                    candidate,
                                    inputUnits: liveUnits,
                                });
                            }}
                        >
                            {t(`actions.${action}`)}
                        </button>
                    ))}
                </div>
            )}
            {usable && !ceilings && (!entry || decision === "confirm") && (
                <p className="fine">{outagesText("configurationRequired")}</p>
            )}
            {outageNotice && <p className="fine">{outageNotice}</p>}
            {entry && (
                <div ref={decisionForm}>
                    <ActionForm
                        permitted={
                            usable &&
                            !changed &&
                            (decision !== "confirm" || !!ceilings) &&
                            !emptyLink
                        }
                        success={null}
                        submit={t(`submit.${entry.decision}`)}
                        variant={
                            decision === "reject" ? "secondary" : "primary"
                        }
                        onSubmit={submit}
                    >
                        {entry.decision === "confirm" ? (
                            <>
                                {liveUnits.scale !== entry.inputUnits.scale && (
                                    <Notice>
                                        {configText("unitChangedDuringEdit", {
                                            current: liveUnits.dc_power,
                                            form: entry.inputUnits.dc_power,
                                        })}
                                    </Notice>
                                )}
                                <p className="fine">{t("confirmHelp")}</p>
                                <OutageFields
                                    candidate={{
                                        starts_at: entry.candidate.starts_at,
                                        ends_at: entry.candidate.ends_at,
                                        title: t(
                                            `recordTitles.${entry.candidate.kind}`,
                                        ),
                                    }}
                                    timezone={timezone}
                                    ceilings={ceilings}
                                    inputUnits={entry.inputUnits}
                                    confirmedDecimal={confirmedDecimal}
                                    dotIssue={dotIssue}
                                    onPanelsChange={() => {
                                        setConfirmedDecimal(null);
                                        setDotIssue(null);
                                    }}
                                    onConfirmDecimal={(typed) => {
                                        setConfirmedDecimal(typed);
                                        setDotIssue(null);
                                    }}
                                />
                            </>
                        ) : entry.decision === "link" ? (
                            !emptyLink && (
                                <Select
                                    label={t("recordedOutage")}
                                    name="incident_id"
                                    defaultValue=""
                                    required
                                >
                                    <option value="">
                                        {t("chooseOutage")}
                                    </option>
                                    {options.map((outage) => (
                                        <option
                                            key={outage.id}
                                            value={outage.id}
                                        >
                                            {t("outageOption", {
                                                title: outage.title,
                                                time: format.time(
                                                    outage.starts_at,
                                                    timezone,
                                                ),
                                            })}
                                        </option>
                                    ))}
                                </Select>
                            )
                        ) : (
                            <>
                                <p className="fine">{t("rejectHelp")}</p>
                                <TextAreaField
                                    label={t("reasonOptional")}
                                    name="reason"
                                    maxLength={2000}
                                />
                            </>
                        )}
                    </ActionForm>
                </div>
            )}
            <div className="button-group">
                {entry && usable && (
                    <button
                        ref={back}
                        className="button secondary"
                        type="button"
                        disabled={busy}
                        onClick={() => setEntry(undefined)}
                    >
                        {t("backToChoices")}
                    </button>
                )}
                <button
                    ref={close}
                    className="button secondary"
                    type="button"
                    disabled={busy}
                    onClick={onClose}
                >
                    {outagesText("closeEditor")}
                </button>
            </div>
        </section>
    );
}
