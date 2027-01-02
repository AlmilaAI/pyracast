"use client";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import type { Plant, PlantScope } from "@/lib/api";
import { ApiError, DisplayError, UnconfirmedError } from "@/lib/api/errors";
import { useApiList, useApiQuery } from "@/lib/api/query";
import { outagesExport } from "@/lib/exports";
import { useFormat } from "@/lib/format/use-format";
import { plantDay } from "@/lib/format/time";
import { useLeaveGuard } from "@/lib/leave-guard";
import { focusFragmentTarget, revealElement } from "@/lib/on-demand";
import { isCheckedLoss, isPartial, questionId } from "@/lib/outages";
import { ExportDownload } from "@/ui/export-download";
import type { components } from "@/lib/schema";
import { routes } from "@/lib/routes";
import { useExportPlant } from "@/ui/export-plant";
import { UnconfirmedNotice, type Submitted } from "@/ui/form";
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
    type InverterReport,
    type Live,
    type OutageChange,
    type OutageEvent,
    type OutageRow,
    type OutageTarget,
    type Workflow,
} from "./outage/model";
import { staleVersion } from "./outage/change";
import {
    classifyReturnChange,
    isAskedAbout,
    openLossPlacement,
    returnActionKey,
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
import { OutageCandidates } from "./outage/outage-candidates";
import { useQuestionFocus } from "./outage/question-focus";
import { OutageCard } from "./outage/outage-card";
import type { OutageCardRow } from "./outage/outage-receipt-model";
import { OutageEditor } from "./outage/outage-editor";
import { PriceStops } from "./outage/price-stops";
import type { Ceilings } from "./outage/outage-fields";

type Configuration = NonNullable<Plant["current_configuration"]>;

// Refused for something a colleague entered since the page was read.
const outdated = (error: unknown) =>
    error instanceof ApiError &&
    (error.code === "capacity_entry_changed" ||
        error.code === "incident_overlap");

// The control that opened a workflow carries both as `data-opens` and `data-outage`.
function openerOf(target: OutageTarget): [opens: string, id: number | ""] {
    if (target.kind !== "create") return [target.kind, target.outage.id];
    if (target.foundStop) return ["found-stop", target.foundStop.id];
    return ["create", ""];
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

function draftInverters(
    data: components["schemas"]["InvertersOutput"] | undefined,
    t: ReturnType<typeof useTranslations<"Connections">>,
    format: ReturnType<typeof useFormat>,
): InverterReport {
    if (data?.unassigned) return { start: "", notes: "" };
    const devices = data?.devices.filter((d) => d.idle || d.missing) ?? [];
    const since = devices[0]?.since;
    const start = since && devices.every((d) => d.since === since) ? since : "";
    // Rated AC cannot establish available panel DC or a station number.
    const power = data?.idle_kw;
    const lines =
        power == null
            ? []
            : [t("affected", { power: format.recordedQuantity(power, "kW") })];
    for (const device of devices) {
        const label = device.address
            ? t("deviceAddress", { address: device.serial })
            : device.serial;
        lines.push(
            [device.station, label, device.idle ? "0 kW" : t("silent")]
                .filter(Boolean)
                .join(" · "),
        );
    }
    const notes = lines.join("\n");
    return {
        start,
        notes:
            notes.length <= 2000
                ? notes
                : notes.slice(0, notes.lastIndexOf("\n", 1998)) + "\n…",
    };
}

export function Outages({
    scope,
    inverterProblem,
    timezone,
    onChanged,
    configuration,
    capacity,
}: {
    scope: PlantScope;
    inverterProblem: boolean;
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
    const { manage: direct, propose, write, keep } = useWorkspaceCapabilities();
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
    const [largeUpdate, setLargeUpdate] = useState<{
        impact: LargeUpdateConfirmation;
        key: string;
    } | null>(null);
    const [updateReceipt, setUpdateReceipt] =
        useState<ForecastUpdateReceipt | null>(null);
    const locked = lossActivity.busy;
    const resource = useApiList(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/",
        { path: scope },
    );
    const [requested, setRequested] = useState(
        () =>
            write &&
            keep &&
            inverterProblem &&
            !!configuration &&
            window.location.hash === "#inverters",
    );
    const readings = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/inverters/",
        { path: scope },
        { enabled: requested && write && keep },
    );
    const connections = useTranslations("Connections");
    const format = useFormat();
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
    if (requested && !readings.fetching) {
        setRequested(false);
        if (write && keep && derived.create && derived.acts && !workflow) {
            const data = readings.error ? undefined : readings.data;
            apply({
                type: "open",
                live,
                target: {
                    kind: "create",
                    inverters: draftInverters(data, connections, format),
                },
            });
        }
    }
    useEffect(() => {
        if (
            workflow?.kind === "create" &&
            workflow.inverters &&
            window.location.hash === "#inverters"
        )
            window.history.replaceState(
                window.history.state,
                "",
                window.location.pathname + window.location.search,
            );
    }, [workflow]);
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

    const [questionGone, setQuestionGone] = useState(false);
    function missingQuestion() {
        setQuestionGone(true);
        if (document.activeElement === document.body)
            revealElement(section.current?.querySelector("h2") ?? null);
    }
    useQuestionFocus(
        "question",
        resource,
        (id) =>
            direct &&
            !!offer?.results.some(
                (row) =>
                    row.open_loss_question &&
                    isAskedAbout(row) &&
                    questionId({ kind: row.open_loss_question, id: row.id }) ===
                        id,
            ),
        missingQuestion,
    );
    const recordFocused = useRef(false);
    useEffect(() => {
        if (
            !recordFocused.current &&
            !resource.loading &&
            /^#outage-\d+$/.test(window.location.hash)
        )
            recordFocused.current = focusFragmentTarget(
                window.location.hash.slice(1),
            );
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
    async function submit(entered: OutageChange): Promise<Submitted> {
        const next = reduceOutages(screen, {
            type: "send",
            payload: attemptPayload(
                entered,
                direct,
                configured,
                screen.attempt,
            ),
            key: largeUpdate?.key ?? crypto.randomUUID(),
            change: entered,
        });
        const phase = next.workflow?.phase;
        if (next === screen || phase?.status !== "sending") return "held";
        setScreen(next);
        const { change, key } = phase.sent;
        setReturnOutcome(null);
        setUpdateReceipt(null);
        let proposal: Proposal | null;
        let forecastUpdate: ForecastUpdateReceipt | null;
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const result = await submitOutageChange(scope, change, {
                key,
                direct,
                confirmLargeUpdate: !!largeUpdate,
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
                setLargeUpdate({ impact, key });
                return "held";
            }
            if (!(error instanceof UnconfirmedError)) setLargeUpdate(null);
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
                if (error instanceof UnconfirmedError || outdated(error))
                    void reload();
                throw error;
            }
            // The list shows the version the change lost to while the form keeps what was typed.
            void reload();
            throw new DisplayError(t("staleEdit"));
        }
        setLargeUpdate(null);
        apply({ type: "answered" });
        return () => finishSent(change, proposal, forecastUpdate);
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
            lost.payload === attemptPayload(change, direct, configured, lost));
    const ceilings: Ceilings | undefined = configuration
        ? {
              rows: capacity.rows,
              netExport: configuration.measurement_basis === "net_export",
              direct,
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
    const dismissConfirm = () => setLargeUpdate(null);
    function open(target: OutageTarget) {
        if (!derived.acts) return;
        setReturnOutcome(null);
        setUpdateReceipt(null);
        dismissConfirm();
        apply({ type: "open", target, live });
    }
    function closeWorkflow() {
        dismissConfirm();
        apply({ type: "close" });
    }
    function showRecord(id: number) {
        flushSync(closeWorkflow);
        revealElement(
            section.current?.querySelector<HTMLElement>(
                `h3[data-outage="${id}"]`,
            ) ?? null,
            "center",
        );
    }
    const today = plantDay(timezone);
    const card = (outage: OutageCardRow) => {
        const placement = openLossPlacement(outage, {
            propose,
            hasCard: true,
        });
        const cardWorkflow = carded?.outage.id === outage.id ? carded : null;
        const resolveLabel = losses(returnActionKey(outage.effect));
        const active = outage.status === "active";
        return (
            <OutageCard
                key={outage.id}
                outage={outage}
                scope={scope}
                tenantId={scope.tenant_id}
                pendingLink={placement.card.link}
                showResolveAction={placement.card.showResolveAction}
                onLossSlot={
                    isAskedAbout(outage) ||
                    (isCheckedLoss(outage.effect) &&
                        lossActivity.editingId === outage.id)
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
                largeConfirm={cardWorkflow && (largeUpdate?.impact ?? null)}
                onDismissConfirm={dismissConfirm}
                onOpen={(kind) => open({ kind, outage })}
                onClose={closeWorkflow}
                onDiscard={() => {
                    dismissConfirm();
                    apply({ type: "discard" });
                }}
                onSubmit={submit}
                onReload={() => void reload()}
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
                </div>
            )}
            <div data-screen-status tabIndex={-1}>
                {questionGone && <Notice>{t("questionGone")}</Notice>}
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
                    inverters={
                        editing.kind === "create"
                            ? editing.inverters
                            : undefined
                    }
                    foundStop={
                        editing.kind === "create"
                            ? editing.foundStop
                            : undefined
                    }
                    stale={editing.stale}
                    timezone={timezone}
                    outages={offer?.results ?? []}
                    onShowRecord={showRecord}
                    ceilings={ceilings}
                    inServiceDcMw={offer?.in_service_dc_mw ?? null}
                    otherInServiceDcMw={offer?.other_in_service_dc_mw}
                    direct={direct}
                    controls={derived}
                    hold={hold}
                    largeConfirm={largeUpdate?.impact ?? null}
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
                    inServiceDcMw={offer?.in_service_dc_mw ?? null}
                    reviewId={reviewId}
                    onReview={setReviewId}
                    onReport={
                        propose && derived.create
                            ? (foundStop) => open({ kind: "create", foundStop })
                            : undefined
                    }
                    onChanged={onChanged}
                    onOutagesReload={resource.reload}
                    onMissingQuestion={missingQuestion}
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
                        const priceStops = list.results.filter(
                            (outage) => outage.price_call,
                        );
                        const activeRows = list.results.filter(
                            (outage) =>
                                !outage.price_call &&
                                (outage.status !== "cancelled" ||
                                    outage.id === open),
                        );
                        const hasOpenPrompt = (outage: OutageRow) =>
                            outage.id === lossActivity.editingId ||
                            openLossPlacement(outage, {
                                propose,
                                hasCard: true,
                            }).upper !== null;
                        const listed = [
                            ...activeRows.filter(hasOpenPrompt),
                            ...activeRows.filter((row) => !hasOpenPrompt(row)),
                        ];
                        const gone: OutageCardRow[] =
                            carded &&
                            !list.results.some((outage) => outage.id === open)
                                ? [
                                      {
                                          ...carded.outage,
                                          price_call: null,
                                          pending_request_id: null,
                                          pending_return_request_id: null,
                                          open_loss_question: null,
                                          open_loss_next_ask_on: null,
                                          open_loss_answer_id: null,
                                          open_loss_recorded_by: null,
                                          open_loss_confirmed_on: null,
                                          open_loss_stations_back: [],
                                          open_loss_reopened_from: null,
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
                                <PriceStops
                                    stops={priceStops}
                                    setting={list.price_stops}
                                    scope={scope}
                                    card={card}
                                    onChanged={reload}
                                />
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
