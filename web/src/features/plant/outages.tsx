"use client";
import dynamic from "next/dynamic";
import { useTranslations } from "next-intl";
import {
    useCallback,
    useEffect,
    useEffectEvent,
    useRef,
    useState,
} from "react";
import type { Plant, PlantScope } from "@/lib/api";
import { DisplayError, UnconfirmedError } from "@/lib/api/errors";
import { useApiList } from "@/lib/api/query";
import { outagesExport } from "@/lib/exports";
import { plantDay } from "@/lib/format/time";
import { useLeaveGuard } from "@/lib/leave-guard";
import { focusFragmentTarget, sectionUnavailable } from "@/lib/on-demand";
import { isCheckedLoss, isPartial, stopHoursFragment } from "@/lib/outages";
import { ExportDownload } from "@/ui/export-download";
import { routes } from "@/lib/routes";
import { useExportPlant } from "@/ui/export-plant";
import {
    followSubmission,
    UnconfirmedNotice,
    WriteFailure,
    type Submitted,
} from "@/ui/form";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";
import { useCodeLabel, useLabel, useReceipt } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import {
    attemptPayload,
    INITIAL_OUTAGES,
    isEnding,
    outageControls,
    reduceOutages,
    type Hold,
    type Live,
    type OutageChange,
    type OutageEvent,
    type OutageRow,
    type OutageTarget,
    type Period,
    type Workflow,
} from "./outage/model";
import { staleVersion } from "./outage/change";
import {
    classifyReturnChange,
    openLossPlacement,
    type ReturnOutcome,
    type Proposal,
} from "./outage/loss-placement";
import {
    ForecastUpdatingReceipt,
    largeUpdateConfirmation,
    type ForecastUpdateReceipt,
    type LargeUpdateConfirmation,
} from "@/ui/forecast-update-feedback";
import { LossQuestions } from "./loss-questions";
import { OutageEditor, type Ceilings } from "./outage/outage-editor";

const OutageCard = dynamic(() =>
    import("./outage/outage-card").then(
        (module) => module.OutageCard,
        sectionUnavailable,
    ),
);

const OutageCandidates = dynamic(() =>
    import("./outage/outage-candidates").then(
        (module) => module.OutageCandidates,
        sectionUnavailable,
    ),
);

type Configuration = NonNullable<Plant["current_configuration"]>;

// The control that opened a workflow carries both as `data-opens` and `data-outage`.
function openerOf(target: OutageTarget): [opens: string, id: number | ""] {
    if (target.kind !== "create") return [target.kind, target.outage.id];
    if (target.foundStop) return ["found-stop", target.foundStop.id];
    return [target.planned ? "plan" : "create", ""];
}

// After a workflow closed or was sent, the focus it lost goes to the control that opened it, else to its outage's
// heading, else to the screen's status messages, else to the screen's heading; a hidden candidate takes no focus.
function returnFocus(screen: HTMLElement, closed: Workflow) {
    const [opens, id] = openerOf(closed);
    const candidates = [
        screen.querySelector(`[data-opens="${opens}"][data-outage="${id}"]`),
        closed.kind !== "create" &&
            screen.querySelector(`h3[data-outage="${id}"]`),
        screen.querySelector("[data-screen-status]:not(:empty)"),
        screen.querySelector("h2"),
    ];
    for (const candidate of candidates) {
        if (!(candidate instanceof HTMLElement)) continue;
        candidate.focus();
        if (document.activeElement === candidate) return;
    }
}

export function Outages({
    scope,
    timezone,
    onChanged,
    configuration,
    capacity,
}: {
    scope: PlantScope;
    timezone: string;
    onChanged: () => Promise<unknown>;
    configuration?: Configuration | null;
    capacity: Plant["capacity"];
}) {
    const t = useTranslations("Outages");
    const losses = useTranslations("OpenLosses");
    const exportFile = useTranslations("ExportFile");
    const reason = useCodeLabel("Outages.proposalReasons");
    const label = useLabel();
    const receipt = useReceipt({ outage: true });
    const { manage: direct, propose } = useWorkspaceCapabilities();
    const plant = useExportPlant();
    const [screen, setScreen] = useState(INITIAL_OUTAGES);
    const [reconciled, setReconciled] = useState<Live>();
    const [reloads, setReloads] = useState(0);
    const [reviewId, setReviewId] = useState<number | null>(null);
    const [candidatesShown, setCandidatesShown] = useState(false);
    const [lossActivity, setLossActivity] = useState<{
        busy: boolean;
        editingId: number | null;
    }>({
        busy: false,
        editingId: null,
    });
    const [lossSlots, setLossSlots] = useState<Record<number, HTMLDivElement>>(
        {},
    );
    const registerLossSlot = useCallback(
        (id: number, node: HTMLDivElement | null) => {
            setLossSlots((current) => {
                if (node ? current[id] === node : !(id in current))
                    return current;
                const next = { ...current };
                if (node) next[id] = node;
                else delete next[id];
                return next;
            });
        },
        [],
    );
    const [returnOutcome, setReturnOutcome] = useState<ReturnOutcome | null>(
        null,
    );
    const [pendingConfirm, setPendingConfirm] = useState<{
        impact: LargeUpdateConfirmation;
        change: OutageChange;
        key: string;
    } | null>(null);
    const [confirmError, setConfirmError] = useState<unknown>(null);
    const [updateReceipt, setUpdateReceipt] =
        useState<ForecastUpdateReceipt | null>(null);
    const locked = lossActivity.busy;
    const resource = useApiList(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/",
        { path: scope },
    );
    const offer = resource.data;
    const live: Live = { offer, direct, configured: !!configuration };
    const apply = (event: OutageEvent) =>
        setScreen((current) => reduceOutages(current, event));
    // The open workflow meets every list it is shown beside, and the viewer's access when that changes alone; a
    // workflow that is sending meets what changed meanwhile once its answer arrived.
    if (
        offer &&
        screen.workflow?.phase.status !== "sending" &&
        (offer !== reconciled?.offer || direct !== reconciled.direct)
    ) {
        setReconciled(live);
        apply({ type: "rowsLoaded", live });
    }
    const controls = outageControls(screen, live);
    const derived =
        direct || propose
            ? {
                  ...controls,
                  acts: controls.acts && reviewId === null && !locked,
              }
            : { ...controls, acts: false, offered: new Set<number>() };
    const { workflow } = screen;
    const section = useRef<HTMLElement>(null);
    const shown = useRef(workflow);
    useEffect(() => {
        const closed = shown.current;
        shown.current = workflow;
        const active = document.activeElement;
        if (!closed || workflow || returnOutcome || !section.current) return;
        if (active && active !== document.body) return;
        returnFocus(section.current, closed);
    }, [workflow, returnOutcome]);

    useEffect(() => {
        if (!resource.loading && /^#outage-\d+$/.test(window.location.hash))
            focusFragmentTarget(window.location.hash.slice(1));
    }, [resource.loading, offer]);

    async function reload() {
        setReloads((count) => count + 1);
        try {
            await onChanged();
        } finally {
            setReloads((count) => count - 1);
        }
    }
    const configured = configuration?.id ?? null;
    async function submit(
        entered: OutageChange,
        options?: { confirmLargeUpdate?: boolean; reuseKey?: string },
    ): Promise<Submitted> {
        const next = reduceOutages(screen, {
            type: "send",
            payload: attemptPayload(entered, direct, configured),
            key: options?.reuseKey ?? crypto.randomUUID(),
            change: entered,
        });
        const phase = next.workflow?.phase;
        if (next === screen || phase?.status !== "sending") return "held";
        setScreen(next);
        const { change, key } = phase.sent;
        setReturnOutcome(null);
        setUpdateReceipt(null);
        setConfirmError(null);
        let proposal: Proposal | null;
        let forecastUpdate: ForecastUpdateReceipt | null;
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const result = await submitOutageChange(scope, change, {
                key,
                direct,
                confirmLargeUpdate: options?.confirmLargeUpdate,
            });
            proposal = result.proposal;
            forecastUpdate = result.forecastUpdate;
        } catch (error) {
            const impact = largeUpdateConfirmation(error);
            if (impact) {
                const reset = reduceOutages(next, {
                    type: "sendFailed",
                    change,
                    current: null,
                    error,
                    direct,
                });
                setScreen(reset);
                setPendingConfirm({ impact, change, key });
                return "held";
            }
            setPendingConfirm(null);
            const current =
                change.action === "create"
                    ? null
                    : staleVersion(error, change.outage.id);
            const failed = reduceOutages(next, {
                type: "sendFailed",
                change,
                current,
                error,
                direct,
            });
            setScreen(failed);
            if (failed.workflow?.phase.status === "saved")
                return () => finishSent(change, null, null);
            if (!current) {
                if (error instanceof UnconfirmedError) void reload();
                throw error;
            }
            // The list shows the version the change lost to while the form keeps what was typed.
            void reload();
            throw new DisplayError(t("staleEdit"));
        }
        setPendingConfirm(null);
        apply({ type: "answered" });
        return () => finishSent(change, proposal, forecastUpdate);
    }
    async function confirmLarge() {
        if (!pendingConfirm) return;
        const target = pendingConfirm;
        setConfirmError(null);
        try {
            await followSubmission(
                await submit(target.change, {
                    confirmLargeUpdate: true,
                    reuseKey: target.key,
                }),
            );
        } catch (error) {
            setConfirmError(error);
        }
    }
    async function finishSent(
        change: OutageChange,
        proposal: Proposal | null,
        forecastUpdate: ForecastUpdateReceipt | null,
    ) {
        const outcome = classifyReturnChange(change, proposal, forecastUpdate);
        try {
            await reload();
        } finally {
            setReturnOutcome(outcome);
            setUpdateReceipt(outcome ? null : forecastUpdate);
            apply({
                type: "sent",
                receipt: outcome ? null : (proposal?.status ?? null),
            });
        }
    }
    const lost = screen.attempt;
    useLeaveGuard(!!lost);
    const attempt =
        lost &&
        ((change: OutageChange) =>
            lost.payload === attemptPayload(change, direct, configured));
    const ceilings: Ceilings | undefined = configuration
        ? {
              rows: capacity.rows,
              capacityHref: direct
                  ? routes.plant(scope.tenant_id, scope.region_id, "settings", {
                        view: "configuration",
                    })
                  : null,
          }
        : undefined;
    const holdText = (hold: Hold) =>
        hold === "held"
            ? t("editorHeld")
            : hold === "removed"
              ? t("targetRemoved")
              : isEnding(hold)
                ? t("staleClosed", { status: label("IncidentStatus", hold) })
                : reason(hold, t("proposalUnavailable"));
    const hold = derived.hold && holdText(derived.hold);
    const unavailable = direct
        ? !configuration && t("configurationRequired")
        : propose &&
          offer &&
          !offer.can_propose &&
          reason(
              offer.proposal_unavailable_reason ?? "",
              t("proposalUnavailable"),
          );
    const editing =
        workflow?.kind === "create" || workflow?.kind === "update"
            ? workflow
            : null;
    const carded =
        workflow?.kind === "resolve" || workflow?.kind === "cancel"
            ? workflow
            : null;
    function dismissConfirm() {
        setPendingConfirm(null);
        setConfirmError(null);
    }
    function open(target: OutageTarget) {
        if (!derived.acts) return;
        setReturnOutcome(null);
        setUpdateReceipt(null);
        dismissConfirm();
        apply({ type: "open", target, live });
    }
    const stopHours =
        (direct || propose) && derived.create && derived.acts
            ? offer?.zero_price_hours?.periods
            : undefined;
    const answering = useRef(false);
    const openStopHours = useEffectEvent((periods: Period[]) => {
        if (
            answering.current ||
            window.location.hash !== stopHoursFragment(periods, timezone)
        )
            return;
        answering.current = true;
        open({ kind: "create", planned: true, stopHours: periods });
    });
    useEffect(() => {
        if (stopHours) openStopHours(stopHours);
    }, [stopHours]);
    function closeWorkflow() {
        dismissConfirm();
        apply({ type: "close" });
    }
    const today = plantDay(timezone);
    const card = (outage: OutageRow) => {
        const placement = openLossPlacement(outage, {
            propose,
            hasCard: true,
            timezone,
            today,
        });
        const cardWorkflow = carded?.outage.id === outage.id ? carded : null;
        const resolveLabel = isPartial(outage.effect)
            ? losses("backInService")
            : t("resolveOutage");
        const active = outage.status === "active";
        return (
            <OutageCard
                key={outage.id}
                outage={outage}
                tenantId={scope.tenant_id}
                pendingLink={placement.card.link}
                showResolveAction={placement.card.showResolveAction}
                onLossSlot={
                    isCheckedLoss(outage.effect) &&
                    (active || lossActivity.editingId === outage.id)
                        ? registerLossSlot
                        : undefined
                }
                resolveLabel={resolveLabel}
                timezone={timezone}
                direct={direct}
                offered={derived.offered.has(outage.id)}
                controls={derived}
                hold={hold}
                configurationChanged={
                    active &&
                    isPartial(outage.effect) &&
                    !!configuration &&
                    outage.declared_configuration_id !== configuration.id
                }
                workflow={cardWorkflow}
                largeConfirm={
                    cardWorkflow ? (pendingConfirm?.impact ?? null) : null
                }
                onConfirmLarge={() => void confirmLarge()}
                onDismissConfirm={dismissConfirm}
                onOpen={(kind) => open({ kind, outage })}
                onClose={closeWorkflow}
                onDiscard={() => {
                    dismissConfirm();
                    apply({ type: "discard" });
                }}
                onSubmit={submit}
                attempt={attempt}
            />
        );
    };
    return (
        <section className="panel" ref={section}>
            <h2 className="sr-only" tabIndex={-1}>
                {t("plantOutages")}
            </h2>
            {(direct || propose) && derived.create && !editing && (
                <div className="toolbar">
                    <button
                        className="button"
                        data-opens="create"
                        data-outage=""
                        disabled={!derived.acts}
                        onClick={() => open({ kind: "create" })}
                    >
                        {t("reportOutage")}
                    </button>
                    <button
                        className="button secondary"
                        data-opens="plan"
                        data-outage=""
                        disabled={!derived.acts}
                        onClick={() => open({ kind: "create", planned: true })}
                    >
                        {t("planOutage")}
                    </button>
                </div>
            )}
            <div data-screen-status tabIndex={-1}>
                {screen.receipt && <Notice>{receipt(screen.receipt)}</Notice>}
                {updateReceipt && (
                    <ForecastUpdatingReceipt
                        receipt={updateReceipt}
                        forecast={{
                            today,
                            href: (date) =>
                                routes.plant(
                                    scope.tenant_id,
                                    scope.region_id,
                                    "forecast",
                                    { date },
                                ),
                        }}
                    />
                )}
                {confirmError != null && <WriteFailure error={confirmError} />}
                {/* The open workflow says the same itself, and the page says it once. */}
                {unavailable && unavailable !== hold && (
                    <Notice>{unavailable}</Notice>
                )}
            </div>
            {editing && (
                <OutageEditor
                    key={editing.kind === "create" ? "new" : editing.outage.id}
                    outage={
                        editing.kind === "create" ? undefined : editing.outage
                    }
                    foundStop={
                        editing.kind === "create"
                            ? editing.foundStop
                            : undefined
                    }
                    planning={
                        editing.kind === "create"
                            ? !!editing.planned
                            : (editing.stale?.before ?? editing.outage)
                                  .status === "planned"
                    }
                    stopHours={
                        editing.kind === "create"
                            ? editing.stopHours
                            : undefined
                    }
                    stale={editing.stale}
                    timezone={timezone}
                    ceilings={ceilings}
                    direct={direct}
                    controls={derived}
                    hold={hold}
                    largeConfirm={pendingConfirm?.impact ?? null}
                    onConfirmLarge={() => void confirmLarge()}
                    onDismissConfirm={dismissConfirm}
                    onSubmit={submit}
                    attempt={attempt}
                    onClose={closeWorkflow}
                />
            )}
            {lost && !editing && !(carded && resource.data) && (
                <UnconfirmedNotice repeatable={false} />
            )}
            {/* An open form stands alone; what it hides keeps its state and its opener. */}
            <div hidden={!!editing}>
                <LossQuestions
                    surface="outages"
                    resource={resource}
                    scope={scope}
                    timezone={timezone}
                    locked={!!workflow || !!lost || reviewId !== null}
                    onChanged={reload}
                    onActivity={setLossActivity}
                    slots={lossSlots}
                    returnOutcome={returnOutcome}
                    onReturnOutcome={setReturnOutcome}
                    onStart={() => {
                        setUpdateReceipt(null);
                        apply({ type: "clearReceipt" });
                    }}
                />
                <OutageCandidates
                    scope={scope}
                    timezone={timezone}
                    direct={direct}
                    locked={!!workflow || !!lost || locked}
                    outages={resource.data?.results}
                    ceilings={ceilings}
                    reviewId={reviewId}
                    onReview={setReviewId}
                    onReport={
                        propose && derived.create
                            ? (foundStop) => open({ kind: "create", foundStop })
                            : undefined
                    }
                    onChanged={onChanged}
                    onOutagesReload={resource.reload}
                    onVisibleChange={setCandidatesShown}
                />
                <Resource resource={resource} loading={t("loadingOutages")}>
                    {(list) => {
                        // The card of the open resolution or cancellation stays among the listed outages while the
                        // workflow is open: also once its outage was cancelled, and from the workflow once it left the list.
                        const open = carded?.outage.id;
                        const cancelled = list.results.filter(
                            (outage) =>
                                outage.status === "cancelled" &&
                                outage.id !== open,
                        );
                        const activeRows = list.results.filter(
                            (outage) =>
                                outage.status !== "cancelled" ||
                                outage.id === open,
                        );
                        const hasOpenPrompt = (outage: OutageRow) =>
                            outage.id === lossActivity.editingId ||
                            openLossPlacement(outage, {
                                propose,
                                hasCard: true,
                                timezone,
                                today,
                            }).upper !== null;
                        const listed = [
                            ...activeRows.filter(hasOpenPrompt),
                            ...activeRows.filter((row) => !hasOpenPrompt(row)),
                        ];
                        const gone =
                            carded &&
                            !list.results.some((outage) => outage.id === open)
                                ? [
                                      {
                                          ...carded.outage,
                                          pending_request_id: null,
                                          pending_return_request_id: null,
                                          open_loss_question: null,
                                          open_loss_next_ask_on: null,
                                          open_loss_answer_id: null,
                                          open_loss_recorded_by: null,
                                          open_loss_confirmed_on: null,
                                      },
                                  ]
                                : [];
                        return (
                            <>
                                {candidatesShown && (
                                    <h3 className="fine">
                                        {t("recordedOutages")}
                                    </h3>
                                )}
                                {!list.results.length && (
                                    <p>{t("noOutagesRecorded")}</p>
                                )}
                                {[...listed, ...gone].map(card)}
                                {cancelled.length > 0 && (
                                    <details>
                                        <summary>
                                            {t("cancelledOutages", {
                                                count: cancelled.length,
                                            })}
                                        </summary>
                                        {cancelled.map(card)}
                                    </details>
                                )}
                                {list.results.length > 0 && (
                                    <div className="toolbar">
                                        <ExportDownload
                                            pending={reloads > 0}
                                            build={() =>
                                                outagesExport(
                                                    plant,
                                                    list.results,
                                                    exportFile("files.outages"),
                                                )
                                            }
                                        />
                                    </div>
                                )}
                            </>
                        );
                    }}
                </Resource>
            </div>
        </section>
    );
}
