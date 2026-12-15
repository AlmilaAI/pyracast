"use client";
import { useTranslations } from "next-intl";
import { useId, useLayoutEffect, useRef, useState } from "react";
import { PendingApproval } from "@/features/inbox/pending-approval";
import type { PlantScope } from "@/lib/api";
import {
    DisplayError,
    liftedInPlace,
    UnconfirmedError,
} from "@/lib/api/errors";
import type { Loaded } from "@/lib/api/query";
import { plantDay, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { dayAfter, plantMidnight } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
import {
    ActionForm,
    Field,
    formText,
    useErrorMessage,
    type Submitted,
} from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { useReceipt } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { Cutoff } from "./outage/cutoff";
import { staleVersion } from "./outage/change";
import type { OutageRow } from "./outage/model";
import { ProposalReason } from "./outage/proposal-reason";

export type LossProps = {
    surface: "forecast" | "outages";
    items: OutageRow[];
    scope: PlantScope;
    timezone: string;
    resource: Loaded<components["schemas"]["IncidentPage"]>;
    onChanged: () => Promise<unknown>;
    locked?: boolean;
    onEditing?: (open: boolean) => void;
};

function focus(control: HTMLElement | null) {
    control?.focus();
}

type Notice = {
    text: string;
    kind?: "error" | "recorded";
    requestId?: number;
};

type ReturnProps = Pick<LossProps, "scope" | "timezone" | "onChanged"> & {
    row: OutageRow;
    direct: boolean;
    first: string;
    today: string;
    close: () => void;
    finish: (notice?: Notice) => Promise<void>;
};

function ReturnForm({
    scope,
    timezone,
    row,
    direct,
    first,
    today,
    close,
    onChanged,
    finish,
}: ReturnProps) {
    const t = useTranslations("OpenLosses");
    const receipt = useReceipt();
    const [attempt, setAttempt] = useState<{ key: string; payload: string }>();
    const payload = (data: FormData) =>
        JSON.stringify([formText(data, "ends_at"), formText(data, "reason")]);
    async function submit(data: FormData): Promise<Submitted> {
        const invalid = t("invalidReturn");
        const ends_at = plantMidnight(data, "ends_at", timezone, () => invalid);
        if (!ends_at) throw new DisplayError(invalid);
        const value = payload(data);
        const key =
            attempt?.payload === value ? attempt.key : crypto.randomUUID();
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const proposal = await submitOutageChange(
                scope,
                {
                    action: "resolve",
                    outage: row,
                    ends_at,
                    reason: formText(data, "reason"),
                },
                { direct, key },
            );
            return () =>
                finish(
                    proposal
                        ? {
                              requestId: proposal.id,
                              text: receipt(proposal.status),
                          }
                        : { kind: "recorded", text: t("returnRecorded") },
                );
        } catch (error) {
            if (liftedInPlace(error)) return;
            if (error instanceof UnconfirmedError) {
                setAttempt({ key, payload: value });
                void onChanged();
            }
            if (!staleVersion(error, row.id)) throw error;
            return () => finish();
        }
    }
    return (
        <ActionForm
            permitted
            success={null}
            submit={t(direct ? "saveReturn" : "sendProposal")}
            attempt={
                attempt && {
                    repeats: (data) => attempt.payload === payload(data),
                }
            }
            onSubmit={submit}
            actions={
                <button
                    type="button"
                    className="button secondary"
                    onClick={close}
                >
                    {t("close")}
                </button>
            }
        >
            <Field
                ref={focus}
                label={t("backInServiceOn")}
                name="ends_at"
                type="date"
                defaultValue={today}
                min={dayAfter(first)}
                max={today}
                required
            />
            {!direct && <ProposalReason />}
        </ActionForm>
    );
}

type Action = { busy: true } | { row: OutageRow; direct: boolean };

export function OpenLossCheck({
    surface,
    scope,
    timezone,
    resource,
    items,
    onChanged,
    locked,
    onEditing,
}: LossProps) {
    const t = useTranslations("OpenLosses");
    const limits = useTranslations("Outages.proposalReasons");
    const format = useFormat();
    const units = usePlantUnits();
    const { manage: direct, propose } = useWorkspaceCapabilities();
    const receipt = useReceipt();
    const message = useErrorMessage();
    const heading = useId();
    const [confirmed, setConfirmed] = useState<Record<number, number>>({});
    const [step, setStep] = useState<Action | Notice>();
    const notice = step && "text" in step ? step : undefined;
    const busy = !!step && !notice;
    const disabled = locked || busy;
    const toggle = useRef<HTMLButtonElement>(null);
    const today = plantDay(timezone);
    const reason = resource.data?.proposal_unavailable_reason;
    const limit = propose && reason === "pending_request_limit";
    const editing = step && "row" in step ? step : undefined;
    const returnRow = editing && items.find((row) => row.id === editing.row.id);
    const changed =
        editing &&
        (direct !== editing.direct ||
            returnRow?.revision !== editing.row.revision ||
            (propose && (limit || returnRow?.pending_request_id != null)));
    const updated = { text: t("alreadyUpdated") };
    async function finish(notice: Notice = updated) {
        setStep({ busy: true });
        try {
            await onChanged();
        } finally {
            setStep(notice);
        }
    }
    if (changed && (!resource.error || resource.denied)) {
        setStep(resource.denied ? undefined : updated);
    }
    useLayoutEffect(() => {
        onEditing?.(busy);
    }, [busy, onEditing]);
    async function verify(row: OutageRow) {
        setStep({ busy: true });
        try {
            const fresh = await resource.reload();
            const current = fresh.results.find((item) => item.id === row.id);
            if (
                current?.status !== "active" ||
                current.revision !== row.revision
            ) {
                setStep(updated);
                return;
            }
            setConfirmed((previous) => ({
                ...previous,
                [row.id]: row.revision,
            }));
            setStep(undefined);
        } catch (error) {
            setStep(
                surface === "outages"
                    ? undefined
                    : { text: message(error), kind: "error" },
            );
        }
    }
    const error = notice?.kind === "error";
    const visible = items.length > 0 && (!resource.error || editing || error);
    const recorded = notice?.kind === "recorded";
    const questions =
        !propose || items.some((row) => row.pending_request_id == null);
    const cutoff = <Cutoff time={resource.data?.morning_update} />;
    return (
        <>
            <p
                role="status"
                tabIndex={-1}
                ref={notice ? focus : null}
                hidden={!notice}
                className={error ? "field-error" : undefined}
            >
                {notice?.text}
            </p>
            {recorded && cutoff}
            {visible && (
                <section
                    aria-labelledby={heading}
                    className="outage-candidates"
                >
                    <h3 id={heading}>{t("heading")}</h3>
                    {items.map((row) => {
                        const pending = propose ? row.pending_request_id : null;
                        const first = toPlantInput(
                            row.starts_at,
                            timezone,
                        ).slice(0, 10);
                        const day = format.day(first).replaceAll(" ", "\u00a0");
                        const question =
                            pending != null
                                ? notice?.requestId !== pending &&
                                  receipt("pending")
                                : row.effect === "stations_out"
                                  ? t("stationsQuestion", {
                                        numbers: row.stations_out.join(", "),
                                        count: row.stations_out.length,
                                        day,
                                    })
                                  : t("panelsQuestion", {
                                        panels: format.recordedQuantityScaled(
                                            row.available_dc_mw,
                                            units.dc_power,
                                            units.scale,
                                        ),
                                        day,
                                    });
                        const active = editing?.row.id === row.id;
                        return (
                            <div className="outage-candidate" key={row.id}>
                                {question && <p>{question}</p>}
                                {pending != null ? (
                                    <PendingApproval
                                        tenantId={scope.tenant_id}
                                        requestId={pending}
                                        subject={row.title}
                                    />
                                ) : (
                                    <div className="button-group">
                                        {confirmed[row.id] === row.revision ? (
                                            <p
                                                role="status"
                                                tabIndex={-1}
                                                ref={focus}
                                            >
                                                {t("stillOpenConfirmed")}
                                            </p>
                                        ) : (
                                            <button
                                                className="button secondary"
                                                type="button"
                                                disabled={disabled}
                                                onClick={() => void verify(row)}
                                            >
                                                {t("stillSo")}
                                            </button>
                                        )}
                                        {first >= today ? (
                                            <p>{t("returnFromTomorrow")}</p>
                                        ) : (
                                            (direct || (propose && !limit)) && (
                                                <button
                                                    ref={
                                                        active
                                                            ? toggle
                                                            : undefined
                                                    }
                                                    className="button"
                                                    type="button"
                                                    aria-expanded={active}
                                                    disabled={disabled}
                                                    onClick={() =>
                                                        setStep({
                                                            row,
                                                            direct,
                                                        })
                                                    }
                                                >
                                                    {t(
                                                        direct
                                                            ? "backInService"
                                                            : "proposeReturn",
                                                    )}
                                                </button>
                                            )
                                        )}
                                    </div>
                                )}
                                {active && !changed && (
                                    <ReturnForm
                                        {...{
                                            scope,
                                            timezone,
                                            row,
                                            direct,
                                            first,
                                            today,
                                            onChanged,
                                            finish,
                                        }}
                                        close={() => {
                                            const button = toggle.current;
                                            setStep(undefined);
                                            requestAnimationFrame(() =>
                                                button?.focus(),
                                            );
                                        }}
                                    />
                                )}
                            </div>
                        );
                    })}
                    {questions && limit && surface === "forecast" && (
                        <p>{limits(reason)}</p>
                    )}
                    {questions && !recorded && cutoff}
                    {questions && propose && (
                        <p className="fine">{t("viewerApprovalHelp")}</p>
                    )}
                </section>
            )}
        </>
    );
}
