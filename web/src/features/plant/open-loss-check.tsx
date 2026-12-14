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

type ReturnProps = Pick<LossProps, "scope" | "timezone" | "onChanged"> & {
    row: OutageRow;
    direct: boolean;
    first: string;
    today: string;
    close: () => void;
    finish: (message: string) => Promise<void>;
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
        const ends_at = plantMidnight(data, "ends_at", timezone, () =>
            t("invalidReturn"),
        );
        if (!ends_at) throw new DisplayError(t("invalidReturn"));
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
                    proposal ? receipt(proposal.status) : t("returnRecorded"),
                );
        } catch (error) {
            if (liftedInPlace(error)) return;
            if (error instanceof UnconfirmedError) {
                setAttempt({ key, payload: value });
                void onChanged();
            }
            if (!staleVersion(error, row.id)) throw error;
            return () => finish(t("alreadyUpdated"));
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

type Action =
    | { kind: "checking" | "refreshing" }
    | { kind: "return"; row: OutageRow; direct: boolean };

export function OpenLossCheck({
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
    const message = useErrorMessage();
    const heading = useId();
    const [confirmed, setConfirmed] = useState<Record<number, number>>({});
    const [action, setAction] = useState<Action>();
    const [notice, setNotice] = useState<{ text: string; error?: boolean }>();
    const status = useRef<HTMLParagraphElement>(null);
    const toggle = useRef<HTMLButtonElement>(null);
    const today = plantDay(timezone);
    const limit =
        propose &&
        resource.data?.proposal_unavailable_reason === "pending_request_limit";
    const editing = action?.kind === "return" ? action : undefined;
    const returnRow = editing && items.find((row) => row.id === editing.row.id);
    const changed =
        editing &&
        (direct !== editing.direct ||
            returnRow?.revision !== editing.row.revision ||
            (propose && (limit || returnRow?.pending_request_id != null)));
    function select(next?: Action) {
        setAction(next);
        setNotice(undefined);
    }
    function announce(text: string, error = false) {
        select();
        setNotice({ text, error });
    }
    async function finish(text: string) {
        select({ kind: "refreshing" });
        await onChanged();
        announce(text);
    }
    if (changed && (!resource.error || resource.denied)) {
        if (resource.denied) select();
        else announce(t("alreadyUpdated"));
    }
    useLayoutEffect(() => {
        onEditing?.(!!action);
    }, [action, onEditing]);
    useLayoutEffect(() => {
        if (notice) status.current?.focus();
    }, [notice]);
    async function verify(row: OutageRow) {
        select({ kind: "checking" });
        try {
            const fresh = await resource.reload();
            const current = fresh.results.find((item) => item.id === row.id);
            if (
                current?.status !== "active" ||
                current.revision !== row.revision
            ) {
                announce(t("alreadyUpdated"));
                return;
            }
            setConfirmed((previous) => ({
                ...previous,
                [row.id]: row.revision,
            }));
            select();
        } catch (error) {
            if (onEditing) select();
            else announce(message(error), true);
        }
    }
    const visible =
        items.length > 0 && (!resource.error || editing || notice?.error);
    return (
        <>
            <p
                role="status"
                tabIndex={-1}
                ref={status}
                hidden={!notice}
                className={notice?.error ? "field-error" : undefined}
            >
                {notice?.text}
            </p>
            {visible && (
                <section
                    aria-labelledby={heading}
                    className="outage-candidates"
                >
                    <h3 id={heading}>{t("heading")}</h3>
                    {items.map((row) => {
                        const first = toPlantInput(
                            row.starts_at,
                            timezone,
                        ).slice(0, 10);
                        const day = format.day(first);
                        const question =
                            row.effect === "stations_out"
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
                                <p>{question}</p>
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
                                            disabled={locked || !!action}
                                            onClick={() => void verify(row)}
                                        >
                                            {t("stillSo")}
                                        </button>
                                    )}
                                    {first >= today ? (
                                        <p>{t("returnFromTomorrow")}</p>
                                    ) : propose &&
                                      row.pending_request_id != null ? (
                                        <PendingApproval
                                            tenantId={scope.tenant_id}
                                            requestId={row.pending_request_id}
                                            subject={row.title}
                                        />
                                    ) : (
                                        (direct || (propose && !limit)) && (
                                            <button
                                                ref={
                                                    active ? toggle : undefined
                                                }
                                                className="button"
                                                type="button"
                                                aria-expanded={active}
                                                disabled={locked || !!action}
                                                onClick={() =>
                                                    select({
                                                        kind: "return",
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
                                            select();
                                            requestAnimationFrame(() =>
                                                button?.focus(),
                                            );
                                        }}
                                    />
                                )}
                            </div>
                        );
                    })}
                    {limit && !onEditing && (
                        <p>{limits("pending_request_limit")}</p>
                    )}
                    <Cutoff time={resource.data?.morning_update} />
                    {propose && (
                        <p className="fine">{t("viewerApprovalHelp")}</p>
                    )}
                </section>
            )}
        </>
    );
}
