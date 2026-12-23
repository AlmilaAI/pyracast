"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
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
import {
    LargeUpdateConfirmNotice,
    largeUpdateConfirmation,
    type LargeUpdateConfirmation,
} from "@/ui/forecast-update-feedback";
import { usePlantUnits } from "@/ui/plant-units";
import { thousandsDotText } from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import type { OutageRow } from "./model";
import { useOutageTitle } from "./outage-title";
import {
    OutageFields,
    outageValues,
    useHeldFocus,
    type Ceilings,
} from "./outage-editor";

type Candidate = components["schemas"]["OutageCandidate"];
// The list still holds answered suggestions of partial losses; no screen shows them.
export type AskedCandidate = Candidate & {
    kind: Exclude<Candidate["kind"], "persistent_derating">;
};
export type CandidateDecision = "confirm" | "link" | "reject";
// A full stop is refused by saying that the plant was running.
export function decisionText(
    kind: Candidate["kind"],
    decision: CandidateDecision,
) {
    return kind === "full_stop" && decision === "reject" ? "running" : decision;
}
type Change =
    | {
          decision: "confirm";
          values: Omit<
              components["schemas"]["OutageCandidateConfirm"],
              "expected_revision"
          >;
      }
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

export function linkable(candidate: Candidate, outages: readonly OutageRow[]) {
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
    decision,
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
    candidate: AskedCandidate;
    decision: CandidateDecision;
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
    const titleOf = useOutageTitle();
    const liveUnits = usePlantUnits();
    const headingId = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    const decisionForm = useRef<HTMLDivElement>(null);
    const back = useRef<HTMLButtonElement>(null);
    const options = linkable(candidate, outages ?? []);
    const soleOutage = options.length === 1 ? options[0] : undefined;
    const [snapshot] = useState(() => ({
        candidate,
        inputUnits: liveUnits,
    }));
    const [confirmedDecimal, setConfirmedDecimal] = useState<string | null>(
        null,
    );
    const [dotIssue, setDotIssue] = useState<ThousandsDotIssue | null>(null);
    const [revision, setRevision] = useState(candidate.revision);
    const [busy, setBusy] = useState(false);
    // The forecasts this record would change; sending it again confirms them.
    const [largeUpdate, setLargeUpdate] =
        useState<LargeUpdateConfirmation | null>(null);
    const { kind, starts_at, ends_at, observed_through } = snapshot.candidate;
    const stopped = kind === "full_stop";
    const stillStanding = stopped && !ends_at;
    const settled = candidate.review_status !== "pending";
    const changed = revision !== candidate.revision;
    const usable = permitted && !settled;
    const emptyLink = decision === "link" && options.length === 0;
    const outageNotice =
        usable && emptyLink
            ? t(outages ? "noMatchingOutages" : "outagesUnavailable")
            : null;
    const formPermitted =
        usable &&
        !changed &&
        (decision !== "confirm" || !!ceilings) &&
        !emptyLink;
    useHeldFocus(emptyLink && !busy ? outageNotice : null, decisionForm, back);
    useEffect(() => {
        heading.current?.focus();
    }, [decision]);
    useEffect(() => {
        const active = document.activeElement;
        if (!usable && (active === document.body || active === heading.current))
            back.current?.focus();
    }, [usable]);

    async function submit(data: FormData): Promise<Submitted> {
        if (!usable || changed) return;
        let change: Change;
        switch (decision) {
            case "confirm": {
                if (data.get("effect") === "reduced_capacity") {
                    const dot = ambiguousThousandsDot(
                        formText(data, "available_dc_mw"),
                        snapshot.inputUnits.scale,
                        "",
                        confirmedDecimal,
                        locale,
                    );
                    if (dot) {
                        setDotIssue(dot);
                        throw new DisplayError(
                            thousandsDotText(
                                dot,
                                snapshot.inputUnits.dc_power,
                                format,
                                configText,
                            ),
                        );
                    }
                }
                setDotIssue(null);
                change = {
                    decision,
                    values: {
                        ...outageValues(
                            data,
                            timezone,
                            outagesText,
                            snapshot.inputUnits.scale,
                        ),
                        ...(largeUpdate && { confirm_large_update: true }),
                    },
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
            const impact = largeUpdateConfirmation(error);
            setLargeUpdate(impact);
            if (impact) return;
            const current = currentCandidate(error, candidate.id);
            if (current) onCurrent(current);
            if (current || notFound(error) || error instanceof UnconfirmedError)
                void onReload().catch(() => {});
            throw error;
        }
    }

    const backAction = (
        <button
            ref={back}
            className="button secondary"
            type="button"
            disabled={busy}
            onClick={onClose}
        >
            {t("backToChoices")}
        </button>
    );

    return (
        <section aria-labelledby={headingId}>
            <h5 id={headingId} ref={heading} tabIndex={-1}>
                {t(`actions.${decisionText(kind, decision)}`)}
            </h5>
            {settled ? (
                <Notice>
                    {t(
                        `decisions.${stopped && candidate.review_status === "rejected" ? "running" : candidate.review_status}`,
                    )}
                </Notice>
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
            {usable && !ceilings && decision === "confirm" && (
                <p className="fine">{outagesText("configurationRequired")}</p>
            )}
            {outageNotice && <p className="fine">{outageNotice}</p>}
            <div ref={decisionForm}>
                {formPermitted && largeUpdate && (
                    <LargeUpdateConfirmNotice
                        impact={largeUpdate}
                        direct
                        submitLabel={t("submit.confirm")}
                        pending={busy}
                        onConfirm={() =>
                            decisionForm.current
                                ?.querySelector("form")
                                ?.requestSubmit()
                        }
                        onEditDate={() => {
                            setLargeUpdate(null);
                            decisionForm.current
                                ?.querySelector<HTMLElement>(
                                    'input[name="starts_at"]',
                                )
                                ?.focus();
                        }}
                    />
                )}
                <ActionForm
                    permitted={formPermitted}
                    success={null}
                    submit={t(`submit.${decisionText(kind, decision)}`)}
                    variant={
                        decision === "reject" || largeUpdate
                            ? "secondary"
                            : "primary"
                    }
                    onEdit={() => setLargeUpdate(null)}
                    onSubmit={submit}
                    actions={backAction}
                >
                    {decision === "confirm" ? (
                        <>
                            {liveUnits.scale !== snapshot.inputUnits.scale && (
                                <Notice>
                                    {configText("unitChangedDuringEdit", {
                                        current: liveUnits.dc_power,
                                        form: snapshot.inputUnits.dc_power,
                                    })}
                                </Notice>
                            )}
                            <OutageFields
                                candidate={{
                                    starts_at,
                                    ends_at: stillStanding
                                        ? observed_through
                                        : ends_at,
                                    effect: stopped
                                        ? "plant_stopped"
                                        : "unknown",
                                    title: t(`recordTitles.${kind}`),
                                }}
                                timezone={timezone}
                                ceilings={ceilings}
                                inputUnits={snapshot.inputUnits}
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
                            {stillStanding && (
                                <p className="fine">{t("stillStanding")}</p>
                            )}
                        </>
                    ) : decision === "link" ? (
                        !emptyLink && (
                            <Select
                                key={
                                    soleOutage
                                        ? `only-${soleOutage.id}`
                                        : "choose"
                                }
                                label={t("recordedOutage")}
                                name="incident_id"
                                defaultValue={
                                    soleOutage ? String(soleOutage.id) : ""
                                }
                                required
                            >
                                {!soleOutage && (
                                    <option value="">
                                        {t("chooseOutage")}
                                    </option>
                                )}
                                {options.map((outage) => (
                                    <option key={outage.id} value={outage.id}>
                                        {t("outageOption", {
                                            title: titleOf(outage),
                                            time: format.time(
                                                outage.starts_at,
                                                timezone,
                                            ),
                                        })}
                                    </option>
                                ))}
                            </Select>
                        )
                    ) : stopped ? (
                        <p>{t("runningEffect")}</p>
                    ) : (
                        <TextAreaField
                            label={t("reasonOptional")}
                            name="reason"
                            maxLength={2000}
                        />
                    )}
                </ActionForm>
            </div>
            {!formPermitted && <div className="button-group">{backAction}</div>}
        </section>
    );
}
