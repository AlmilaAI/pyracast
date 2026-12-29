"use client";
import dynamic from "next/dynamic";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { UnconfirmedError } from "@/lib/api/errors";
import { cadence, useApiQuery } from "@/lib/api/query";
import { productionExport } from "@/lib/exports";
import { sectionUnavailable } from "@/lib/on-demand";
import { qualityOf } from "@/lib/production";
import { localHourBounds, plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { useLeaveGuard } from "@/lib/leave-guard";
import type { Vocabulary } from "@/lib/vocabulary";
import { PlantSectionLoading } from "@/features/plant/on-demand-section";
import { ExportDownload } from "@/ui/export-download";
import { useExportPlant } from "@/ui/export-plant";
import {
    CheckboxField,
    ControlField,
    UnconfirmedNotice,
    WriteFailure,
} from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice, ReadFailed } from "@/ui/ui";
import { useCodeLabel, useLabel, useReceipt } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { DayNav } from "@/ui/day-nav";
import { IntervalEditor } from "./history/interval-editor";
import {
    daylightGroups,
    groupIntervals,
    intervalKey,
    mostFrequentReason,
    revertibleHourGroup,
    sameInterval,
    saveFailure,
    sharedMark,
    type GroupRevertOutcome,
    type History,
    type Interval,
    type Write,
} from "./history/model";
import { ProposalDraft } from "./history/proposal-draft";
import { canStage, effectiveRevertFor } from "./history/proposal";
import { ProductionTable } from "./history/production-table";
import {
    canAct,
    controls,
    dropped,
    editorUnsaved,
    initialScreen,
    locked,
    reduceScreen,
    repeatsAttempt,
    repeatsOrphan,
    unsentInput,
    type Access,
    type ScreenEvent,
} from "./history/screen";
import { ProductionSourceDetails } from "./history/source-details";

const ProductionImport = dynamic(
    () =>
        import("./production-import").then(
            (module) => module.ProductionImport,
            sectionUnavailable,
        ),
    { loading: PlantSectionLoading },
);

type Bounds = Pick<Interval, "starts_at" | "ends_at">;

export type ShownDay = { date: string; unsent: boolean };

export function ProductionHistory({
    scope,
    configuration,
    basis,
    marketReadings,
    showMeteringChecklist = false,
    timezone,
    day: requestedDay,
    baseDay,
    onDay,
    onKeepDay,
    onShown,
    onSaved,
}: {
    scope: PlantScope;
    configuration?: number;
    basis?: Vocabulary["MeasurementBasis"];
    // Whether the plant's production also arrives from the market's meter.
    marketReadings: boolean;
    showMeteringChecklist?: boolean;
    timezone: string;
    day?: string;
    baseDay: string | undefined;
    onDay: (day: string) => void;
    onKeepDay: (day: string) => void;
    onShown: (shown: ShownDay | null) => void;
    onSaved: () => Promise<unknown>;
}) {
    const t = useTranslations("ProductionHistory");
    const locale = useLocale();
    const format = useFormat();
    const units = usePlantUnits();
    const receipt = useReceipt();
    const reason = useCodeLabel("ProductionHistory.reasons");
    const label = useLabel();
    const { manage: canManage, propose } = useWorkspaceCapabilities();
    const proposals = useTranslations("ChangeRequests");
    const plant = useExportPlant();
    const [reconciled, setReconciled] = useState<{
        history: History;
        at: number;
    }>();
    const unitKey = `${units.energy}:${units.hourly_decimals}`;
    const [lastUnitKey, setLastUnitKey] = useState(unitKey);
    // The server builds days in the zone it answers with; the last answer bounds the day picker.
    const yesterday = plantDay(reconciled?.history.timezone ?? timezone, -1);
    const shown = (day?: string) => (day && day <= yesterday ? day : yesterday);
    const date = shown(requestedDay);
    // A step taken while a day change loads continues from the day being navigated to.
    const stepFrom = shown(baseDay);
    const access: Access = !configuration
        ? "none"
        : canManage
          ? "direct"
          : propose
            ? "propose"
            : "none";
    const [screen, setScreen] = useState(() => initialScreen(date, access));
    // Each message replaces the spoken node, so a message said again is announced again.
    const [message, setSaid] = useState({ text: "", spoken: false, count: 0 });
    const setMessage = (text: string, spoken = false) =>
        setSaid((said) => ({ text, spoken, count: said.count + 1 }));
    // What changes in the panel of the unsent correction is seen there.
    const announce = (text: string) => setMessage(text, true);
    // Saves whose reload of these rows is still running; no export is built from rows being reloaded.
    const [reloads, setReloads] = useState(0);
    const scopeKey = `${scope.plant_id}:${date}`;
    const [expandedState, setExpandedState] = useState<{
        scopeKey: string;
        keys: Set<string>;
    }>(() => ({ scopeKey, keys: new Set() }));
    const expandedHours =
        expandedState.scopeKey === scopeKey
            ? expandedState.keys
            : new Set<string>();
    const toggleHour = (key: string) =>
        setExpandedState((current) => {
            const next = new Set(
                current.scopeKey === scopeKey ? current.keys : [],
            );
            if (next.has(key)) next.delete(key);
            else next.add(key);
            return { scopeKey, keys: next };
        });
    const [entryDay, setEntryDay] = useState<string>();
    const editButtons = useRef(new Map<string, HTMLButtonElement>());
    const pendingFocus = useRef<string | null>(null);
    const summaryRef = useRef<HTMLDivElement>(null);
    const orphanCancel = useRef<HTMLButtonElement>(null);
    const { editor, draft } = screen;
    const reading = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/",
        {
            path: scope,
            query: { start_date: date, end_date: date, native_intervals: true },
        },
        { poll: editor.status === "closed" ? cadence.slow : false },
    );
    const apply = (event: ScreenEvent) =>
        setScreen((current) => reduceScreen(current, event));
    if (screen.day !== date || screen.access !== access) {
        const shownDay = reduceScreen(screen, { type: "dayShown", day: date });
        const next = reduceScreen(shownDay, { type: "accessChanged", access });
        setScreen(next);
        // An access change replaces the notice of an earlier one, or clears it when it dropped nothing.
        if (screen.access !== access)
            setMessage(
                dropped(shownDay, next) ? t("access_dropped", { access }) : "",
            );
    }
    const expected = configuration ?? null;
    const mismatched =
        reading.data !== undefined &&
        reading.data.configuration_id !== expected;
    const [resync, setResync] = useState("");
    const [attempt, setAttempt] = useState(0);
    const token = mismatched
        ? `${date}/${expected}/${reading.data?.configuration_id}/${attempt}`
        : "";
    const resyncing = !!token && resync !== token;
    const triggerResync = useEffectEvent(() => onSaved());
    useEffect(() => {
        if (!token) return;
        let active = true;
        const done = () => {
            if (active) setResync(token);
        };
        void triggerResync().then(done, done);
        return () => {
            active = false;
        };
    }, [token]);
    const history = mismatched ? undefined : reading.data;
    // A read answering the same rows keeps their object, so each answered read is told by its time.
    if (
        history &&
        (history !== reconciled?.history || reading.updatedAt !== reconciled.at)
    ) {
        setReconciled({ history, at: reading.updatedAt });
        apply({ type: "rowsLoaded", day: date, history, locale });
    }
    if (lastUnitKey !== unitKey) {
        setLastUnitKey(unitKey);
        setScreen((current) =>
            reduceScreen(current, {
                type: "unitChanged",
                unit: units.energy,
                decimals: units.hourly_decimals,
                locale,
            }),
        );
    }
    const derived = controls(screen, history?.intervals);
    useLeaveGuard(draft !== null || editorUnsaved(editor));
    const unsent = unsentInput(screen);
    useEffect(() => {
        onShown({ date, unsent });
        return () => onShown(null);
    }, [onShown, date, unsent]);
    useEffect(() => {
        if (editor.status !== "closed" || !history || !pendingFocus.current)
            return;
        const button = editButtons.current.get(pendingFocus.current);
        pendingFocus.current = null;
        if (button && !button.disabled) button.focus();
        else summaryRef.current?.focus();
    }, [editor.status, history, entryDay]);
    useEffect(() => {
        const active = document.activeElement;
        // The editor's form is gone, so a focus lost with it moves to the editor's one control left.
        if (
            editor.status === "orphaned" &&
            (!active || active === document.body)
        )
            orphanCancel.current?.focus();
    }, [editor.status]);
    const rows = history?.intervals ?? [];
    const day = history?.days.find((day) => day.date === date);
    const zone = history?.timezone ?? timezone;
    const groups = groupIntervals(rows, { date, timezone: zone });
    const daylight = daylightGroups(groups, day?.daylight_windows ?? []);
    const editing =
        editor.status !== "closed" && editor.status !== "orphaned"
            ? editor.key
            : undefined;
    // The open editor's group stays in view while it exists, also once a read moved it out of daylight.
    const visibleGroups =
        screen.fullDay || !daylight.length
            ? groups
            : groups.filter(
                  (group) =>
                      daylight.includes(group) ||
                      (group.kind === "interval"
                          ? group.key === editing
                          : group.rows.some(
                                (row) => intervalKey(row) === editing,
                            )),
              );
    const visibleIntervals = visibleGroups.flatMap((group) =>
        group.kind === "interval" ? [group.row] : group.rows,
    );
    const missing = visibleIntervals.filter(
        (row) => row.effective == null,
    ).length;
    const time = format.intervals(
        zone,
        [
            ...groups,
            ...rows.flatMap((row) => [
                row,
                ...row.provider_originals,
                ...row.other_basis_observations,
                ...(row.revert_effective?.intervals ?? []),
            ]),
            ...(editor.status !== "closed"
                ? (editor.revertEffective?.intervals ?? [])
                : []),
            ...(editor.status === "group_revert_ready" ||
            editor.status === "group_revert_saving"
                ? editor.groupOutcome.intervals
                : []),
            ...(draft?.items.flatMap<Bounds>((item) => {
                const hour = localHourBounds(item.starts_at, zone);
                return item.action === "revert"
                    ? [
                          ...(hour ? [hour] : []),
                          item,
                          ...(effectiveRevertFor(
                              item,
                              draft.items,
                              draft.batchPreview,
                              draft.unit,
                          )?.intervals ?? []),
                      ]
                    : [...(hour ? [hour] : []), item];
            }) ?? []),
        ].map((bounds) => [bounds.starts_at, bounds.ends_at] as const),
    );
    const intervalLabel = (row: Bounds) =>
        `${time(row.starts_at)}–${time(row.ends_at)}`;
    const staged = new Set(
        draft && !derived.away ? draft.items.map((item) => item.key) : [],
    );
    const refusalKeys = new Set(
        draft?.send.status === "failed"
            ? draft.send.refusals.map((refusal) => refusal.key)
            : [],
    );
    const openHours = new Set(
        visibleGroups
            .filter(
                (group) =>
                    group.kind === "hour" &&
                    (expandedHours.has(group.key) ||
                        group.rows.some((row) => {
                            const key = intervalKey(row);
                            return (
                                key === editing ||
                                staged.has(key) ||
                                refusalKeys.has(key)
                            );
                        })),
            )
            .map((group) => group.key),
    );
    const saving = locked(editor);
    // An orphaned editor's repeat sends its retained write, which can differ from the entry it shows.
    const retained = (write: Write) =>
        write.action === "revert"
            ? t("remove_correction")
            : t("save_value", {
                  energy: format.hourly(write.change.energy ?? 0, {
                      scale:
                          write.unit === "MWh" && write.displayUnit === "kWh"
                              ? 1000
                              : 1,
                      hourly_decimals: write.decimals,
                  }),
                  unit: write.displayUnit,
                  quality: label(
                      "ObservationQuality",
                      qualityOf(write.change.quality),
                  ),
              });
    const orphanRepeats = repeatsOrphan(screen);
    const datedInterval = (key: string) => {
        const [start = "", end = ""] = key.split("/");
        return `${format.date(start, zone)}, ${time(start)}–${time(end)}`;
    };

    // Applies an event decided on the shown state; null when the screen refuses it.
    function request(event: ScreenEvent) {
        const next = reduceScreen(screen, event);
        if (next === screen) return null;
        setScreen(next);
        return next;
    }
    async function reloadAfterSave() {
        setReloads((count) => count + 1);
        try {
            await onSaved();
        } finally {
            setReloads((count) => count - 1);
        }
    }
    function selectDate(value: string) {
        if (!value || value > yesterday || !derived.dayNav) return;
        onDay(value);
        setMessage("");
    }
    function cancel(key: string) {
        if (request({ type: "cancel" })) pendingFocus.current = key;
    }
    // The panel of the first staged interval takes the focus itself.
    function focusAfterStaging(key: string) {
        if (draft) pendingFocus.current = key;
    }
    function stage(row: Interval, action: "set" | "revert") {
        const key = intervalKey(row);
        const next = request({ type: "stage", row, action, locale });
        if (next?.editor.status !== "closed") return;
        focusAfterStaging(key);
        announce(
            proposals(staged.has(key) ? "stagedUpdated" : "staged", {
                interval: intervalLabel(row),
            }),
        );
    }
    function stageGroupRevert(
        row: Interval,
        group: { hour: Bounds; rows: Interval[] },
    ) {
        const next = request({ type: "stageGroupRevert", rows: group.rows });
        if (next?.editor.status !== "closed") return;
        focusAfterStaging(intervalKey(row));
        announce(
            proposals("staged", {
                interval: intervalLabel(group.hour),
            }),
        );
    }
    function stageDraftGroupRevert(
        hour: Bounds,
        groupRows: readonly Interval[],
    ) {
        const next = request({ type: "stageGroupRevert", rows: groupRows });
        if (!next) return;
        announce(
            proposals("staged", {
                interval: intervalLabel(hour),
            }),
        );
    }
    function unstage(key: string) {
        const item = draft?.items.find((item) => item.key === key);
        const next = item && request({ type: "remove", key });
        if (!item || !next) return;
        announce(proposals("stagedRemoved", { interval: intervalLabel(item) }));
        if (!next.draft) summaryRef.current?.focus();
    }
    function unstageGroup(hour: Bounds, keys: readonly string[]) {
        const next = request({ type: "removeMany", keys });
        if (!next) return;
        announce(proposals("stagedRemoved", { interval: intervalLabel(hour) }));
        if (!next.draft) summaryRef.current?.focus();
    }
    function finish(text: string) {
        setMessage(text);
        summaryRef.current?.focus();
    }
    function editStaged(key: string) {
        const row = rows.find((row) => intervalKey(row) === key);
        // The editor opens in its row, so a row outside daylight brings the full day into view.
        if (row)
            request({
                type: "open",
                row,
                reveal: !visibleIntervals.includes(row),
                unit: units.energy,
                decimals: units.hourly_decimals,
                locale,
            });
    }
    async function reloadEditor() {
        const next = request({ type: "reload" });
        if (next?.editor.status !== "reloading") return;
        const { key } = next.editor;
        setMessage("");
        try {
            const updated = await reading.reload();
            if (updated.configuration_id !== expected)
                throw new Error(t("update_failed"));
            apply({ type: "rowsLoaded", day: date, history: updated, locale });
        } catch (error) {
            apply({ type: "reloadFailed", key, error });
        }
    }
    function save(
        row: Interval,
        action: "set" | "revert",
        confirmImplausible = false,
    ) {
        const sending = request({
            type: "save",
            row,
            action,
            confirmImplausible,
            locale,
        })?.editor;
        if (sending?.status === "saving")
            void deliver(sending.write, sending.key);
    }
    function repeatOrphan() {
        const sending = request({ type: "repeat" })?.editor;
        if (sending?.status === "orphaned" && sending.write)
            void deliver(sending.write, sending.key);
    }
    async function deliver(write: Write, key: string) {
        if (!configuration) return;
        setMessage("");
        try {
            await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/changes/",
                {
                    path: scope,
                    body: {
                        configuration_id: configuration,
                        unit: write.unit,
                        changes: [write.change],
                        confirm_implausible: write.confirmImplausible,
                    },
                },
            );
            pendingFocus.current = key;
            apply({ type: "saved" });
            setMessage(write.action === "revert" ? t("reverted") : t("saved"));
            await reloadAfterSave();
        } catch (error) {
            const failure = saveFailure(error);
            apply({
                type: "saveFailed",
                error,
                implausible: failure.implausible,
                partialHourCoverage: failure.partialHourCoverage,
            });
            if (error instanceof UnconfirmedError)
                void reading.reload().catch(() => undefined);
        }
    }
    async function previewGroupRevert(groupRows: Interval[]) {
        if (!configuration) return;
        const next = request({ type: "groupRevertPreview", groupRows });
        if (next?.editor.status !== "group_revert_previewing") return;
        setMessage("");
        try {
            const response = await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/changes/preview/",
                {
                    path: scope,
                    body: {
                        configuration_id: configuration,
                        unit: "MWh",
                        changes: groupRows.map((row) => ({
                            starts_at: row.starts_at,
                            ends_at: row.ends_at,
                            expected_revision_id: row.revision_id,
                            action: "revert" as const,
                            quality: "valid" as const,
                            source: "operator",
                        })),
                    },
                },
            );
            const groupTokens = new Map<string, string>();
            const seen = new Map<
                string,
                GroupRevertOutcome["intervals"][number]
            >();
            let firstToken = "";
            for (const row of groupRows) {
                const entry = response.changes.find((change) =>
                    sameInterval(change, row),
                );
                const token = entry?.revert_effective?.token;
                if (!token) throw new Error(t("update_failed"));
                if (!firstToken) firstToken = token;
                groupTokens.set(intervalKey(row), token);
                for (const restored of entry.revert_effective?.intervals ??
                    []) {
                    const restoredKey = intervalKey(restored);
                    if (!seen.has(restoredKey)) seen.set(restoredKey, restored);
                }
            }
            const groupOutcome: GroupRevertOutcome = {
                intervals: [...seen.values()].sort(
                    (a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at),
                ),
                token: firstToken,
            };
            apply({
                type: "groupRevertPreviewLoaded",
                groupOutcome,
                groupTokens: Object.fromEntries(groupTokens),
            });
        } catch (error) {
            apply({ type: "groupRevertPreviewFailed", error });
        }
    }
    async function confirmGroupRevert() {
        if (!configuration) return;
        const next = request({ type: "groupRevertConfirm" });
        if (next?.editor.status !== "group_revert_saving") return;
        const { key, groupRows, groupTokens } = next.editor;
        setMessage("");
        try {
            await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/changes/",
                {
                    path: scope,
                    body: {
                        configuration_id: configuration,
                        unit: "MWh",
                        changes: groupRows.map((row) => ({
                            starts_at: row.starts_at,
                            ends_at: row.ends_at,
                            expected_revision_id: row.revision_id,
                            action: "revert" as const,
                            quality: "valid" as const,
                            source: "operator",
                            expected_revert_token:
                                groupTokens[intervalKey(row)],
                        })),
                    },
                },
            );
            pendingFocus.current = key;
            apply({ type: "groupRevertSaved" });
            setMessage(t("reverted"));
            await reloadAfterSave();
        } catch (error) {
            apply({ type: "groupRevertFailed", error });
            if (error instanceof UnconfirmedError)
                void reading.reload().catch(() => undefined);
        }
    }
    const unavailableCode = (row: Interval | undefined) =>
        canManage
            ? row?.edit_unavailable_reason
            : row?.proposal_unavailable_reason;
    const unavailable = (row: Interval | undefined) => {
        const code = unavailableCode(row);
        return code ? reason(code, t("unavailable")) : t("unavailable");
    };
    const canSet = (row: Interval) =>
        access === "direct"
            ? row.can_edit
            : access === "propose" && canStage(row, "set");
    const noneAvailable =
        (canManage || propose) &&
        rows.length > 0 &&
        !rows.some((row) =>
            canManage
                ? row.can_edit || row.can_revert
                : row.can_propose || row.can_propose_revert,
        );
    const isUnsupported = (row: Interval) =>
        Boolean(configuration) &&
        unavailableCode(row) === "unsupported_interval";
    const hasUnsupported =
        !noneAvailable &&
        access !== "none" &&
        visibleIntervals.some((row) => !canSet(row) && isUnsupported(row));
    const rowUnavailable = (row: Interval) =>
        isUnsupported(row) || noneAvailable || access === "none"
            ? ""
            : unavailable(row);
    const orphaned = {
        unavailable: t("interval_changed"),
        held: t("interval_held"),
        day_left: t("interval_day_left"),
    };
    // The day_left text speaks of the write still running; once it failed, the editor says it was not saved and why.
    const orphanNotice = (
        orphan: Extract<typeof editor, { status: "orphaned" }>,
    ) =>
        orphan.cause !== "day_left" || orphan.pendingWrite
            ? orphaned[orphan.cause]
            : orphan.attempt
              ? ""
              : t("interval_day_left_unsaved");
    // The answer an orphaned editor last got, unless it is the lost one its attempt tells.
    const orphanAnswer =
        editor.status === "orphaned" &&
        !(editor.error instanceof UnconfirmedError)
            ? editor.error
            : undefined;
    const retryRead = () =>
        mismatched ? setAttempt((n) => n + 1) : reading.retry();
    const historyLoading = reading.loading || resyncing;
    const hasValues = rows.some((row) => row.effective != null);
    const emptyDay = Boolean(history && !hasValues);
    const officialReadings =
        marketReadings || rows.some((row) => row.provider_originals.length > 0);
    const dayMark = sharedMark(rows, officialReadings);
    const firstEditable = visibleIntervals.find((row) => canAct(access, row));
    const tableShown =
        hasValues ||
        entryDay === date ||
        editor.status !== "closed" ||
        (draft !== null && !derived.away) ||
        rows.some(
            (row) =>
                row.pending_request_id != null ||
                row.other_basis_observations.length > 0,
        );
    const exportDownload =
        history && hasValues ? (
            <ExportDownload
                pending={saving || reloads > 0}
                build={() =>
                    productionExport(
                        { ...plant, timezone: history.timezone },
                        date,
                        rows,
                        t("file"),
                    )
                }
            />
        ) : null;
    const historySummary = (
        <>
            <ProductionSourceDetails scope={scope} />
            {historyLoading ? (
                <p role="status">{t("loading_production_history")}</p>
            ) : !history ? (
                <>
                    {editor.status !== "closed" &&
                        editor.status !== "orphaned" &&
                        editor.attempt && (
                            <UnconfirmedNotice repeatable={false} />
                        )}
                    <ReadFailed
                        resource={{
                            error: reading.error ?? t("update_failed"),
                            retry: retryRead,
                        }}
                    />
                </>
            ) : (
                <>
                    <div
                        className="production-summary"
                        role="group"
                        aria-label={t("production_intervals")}
                        tabIndex={-1}
                        ref={summaryRef}
                    >
                        <strong>
                            {emptyDay
                                ? t("no_values")
                                : day?.total_mwh == null
                                  ? t("total_unavailable")
                                  : t("total", {
                                        total: format.summary(
                                            day.total_mwh,
                                            units,
                                        ),
                                        unit: units.energy,
                                    })}
                        </strong>
                        {dayMark && (
                            <span>
                                {t(
                                    dayMark === "provisional"
                                        ? "all_provisional"
                                        : dayMark,
                                )}
                            </span>
                        )}
                        {!emptyDay && missing > 0 && (
                            <span>
                                {t("missing_intervals", { count: missing })}
                            </span>
                        )}
                    </div>
                    {noneAvailable && (
                        <Notice>
                            {t("none_available", {
                                reason: unavailable(mostFrequentReason(rows)),
                            })}
                        </Notice>
                    )}
                    {hasUnsupported && (
                        <p className="fine">
                            {reason("unsupported_interval", t("unavailable"))}
                        </p>
                    )}
                </>
            )}
        </>
    );
    const historyTable =
        historyLoading || !history || rows.length === 0 ? null : !tableShown ? (
            firstEditable && (
                <button
                    className="text-button"
                    type="button"
                    onClick={() => {
                        pendingFocus.current = intervalKey(firstEditable);
                        setEntryDay(date);
                    }}
                >
                    {t("enter_values")}
                </button>
            )
        ) : (
            <ProductionTable
                tenantId={scope.tenant_id}
                visibleGroups={visibleGroups}
                openHours={openHours}
                onToggleHour={toggleHour}
                stagedKeys={staged}
                officialReadings={officialReadings}
                dayMark={dayMark}
                basis={basis}
                time={time}
                intervalLabel={intervalLabel}
                canManage={canManage}
                canAct={(row) => canAct(access, row)}
                canSet={canSet}
                hasConfiguration={Boolean(configuration)}
                actionsDisabled={!derived.rowActions}
                editingKey={editing}
                editButtons={editButtons}
                unavailable={rowUnavailable}
                onOpen={(row) =>
                    request({
                        type: "open",
                        row,
                        unit: units.energy,
                        decimals: units.hourly_decimals,
                        locale,
                    })
                }
                renderEditor={(row) => {
                    if (editor.status === "closed") return null;
                    const groupRevert =
                        access === "direct"
                            ? revertibleHourGroup(
                                  rows,
                                  row,
                                  (r) => r.can_revert,
                              )
                            : access === "propose"
                              ? revertibleHourGroup(rows, row, (r) =>
                                    canStage(r, "revert"),
                                )
                              : null;
                    const draftCoverageRefused =
                        draft !== null &&
                        groupRevert !== null &&
                        ((draft.batchPreview.status === "failed" &&
                            saveFailure(draft.batchPreview.error)
                                .partialHourCoverage) ||
                            (draft.send.status === "failed" &&
                                saveFailure(draft.send.error)
                                    .partialHourCoverage)) &&
                        draft.items.some(
                            (item) =>
                                item.action === "revert" &&
                                groupRevert.rows.some(
                                    (r) => intervalKey(r) === item.key,
                                ),
                        );
                    return (
                        <IntervalEditor
                            row={row}
                            basis={basis}
                            timezone={zone}
                            editor={editor}
                            intervalLabel={intervalLabel}
                            canManage={canManage}
                            canSet={canSet(row)}
                            groupRevert={groupRevert}
                            draftCoverageRefused={draftCoverageRefused}
                            staged={staged.has(intervalKey(row))}
                            saving={saving}
                            onChange={(change) =>
                                apply({ type: "change", ...change })
                            }
                            onConfirmDecimal={(value) =>
                                apply({
                                    type: "confirmDecimal",
                                    value,
                                })
                            }
                            onSave={(action, confirmImplausible) => {
                                if (canManage)
                                    void save(row, action, confirmImplausible);
                                else stage(row, action);
                            }}
                            onGroupRevertPreview={(groupRows) =>
                                void previewGroupRevert(groupRows)
                            }
                            onGroupRevertConfirm={() =>
                                void confirmGroupRevert()
                            }
                            onGroupStageRevert={() => {
                                if (groupRevert)
                                    stageGroupRevert(row, groupRevert);
                            }}
                            onCancel={() => cancel(intervalKey(row))}
                            onReload={() => void reloadEditor()}
                        />
                    );
                }}
            />
        );
    return (
        <section className="panel production-workspace">
            <h2 className="sr-only">{t("actuals")}</h2>
            <div className="production-controls">
                <DayNav
                    date={date}
                    stepFrom={stepFrom}
                    last={yesterday}
                    disabled={!derived.dayNav}
                    onSelect={selectDate}
                />
                {hasValues && (
                    <CheckboxField
                        label={t("show_full_day")}
                        checked={screen.fullDay}
                        disabled={!derived.fullDay}
                        onChange={(on) => apply({ type: "fullDay", on })}
                    />
                )}
            </div>
            {message.text &&
                (message.spoken ? (
                    <p className="sr-only" role="status">
                        <span key={message.count}>{message.text}</span>
                    </p>
                ) : (
                    <Notice>
                        <span key={message.count}>{message.text}</span>
                    </Notice>
                ))}
            {editor.status === "editing" && editor.reloaded && (
                <Notice>{t("reloaded_draft_preserved")}</Notice>
            )}
            {history && reading.error && (
                <Notice error>
                    {t("refresh_failed", { error: reading.error })}
                </Notice>
            )}
            {editor.status === "orphaned" && (
                <div className="production-row-editor">
                    {editor.attempt ? (
                        <UnconfirmedNotice
                            lead={orphanNotice(editor)}
                            repeatable={orphanRepeats && repeatsAttempt(editor)}
                        />
                    ) : (
                        orphanAnswer === undefined && (
                            <Notice error>{orphanNotice(editor)}</Notice>
                        )
                    )}
                    {orphanAnswer !== undefined && (
                        <WriteFailure
                            error={orphanAnswer}
                            lead={
                                editor.attempt
                                    ? undefined
                                    : orphanNotice(editor)
                            }
                        />
                    )}
                    <ControlField
                        label={t("attempted_energy", {
                            interval: datedInterval(editor.key),
                            unit: editor.unit,
                        })}
                    >
                        <input value={editor.energy} readOnly />
                    </ControlField>
                    <div className="button-group">
                        {editor.attempt &&
                            (orphanRepeats ||
                                (editor.pendingWrite &&
                                    editor.error !== undefined)) && (
                                <button
                                    className="button"
                                    type="button"
                                    disabled={saving}
                                    onClick={repeatOrphan}
                                >
                                    {saving
                                        ? t("saving")
                                        : retained(editor.attempt)}
                                </button>
                            )}
                        <button
                            ref={orphanCancel}
                            className="button secondary"
                            type="button"
                            disabled={saving}
                            onClick={() => cancel(editor.key)}
                        >
                            {t("cancel")}
                        </button>
                    </div>
                </div>
            )}
            {canManage ? (
                <ProductionImport
                    key={scope.plant_id}
                    scope={scope}
                    current={Boolean(configuration)}
                    onChanged={() => void reloadAfterSave()}
                    summary={historySummary}
                    footerAction={exportDownload}
                    primaryUpload={emptyDay}
                    showMeteringChecklist={showMeteringChecklist}
                    historyLoading={historyLoading}
                    editing={editor.status !== "closed"}
                >
                    {historyTable}
                </ProductionImport>
            ) : (
                <>
                    {historySummary}
                    {configuration && draft && (
                        <ProposalDraft
                            key={draft.day}
                            scope={scope}
                            configuration={configuration}
                            timezone={zone}
                            draft={draft}
                            controls={derived}
                            rows={history?.intervals}
                            intervalLabel={intervalLabel}
                            request={request}
                            onEvent={apply}
                            onEdit={editStaged}
                            onRemove={unstage}
                            onRemoveGroup={unstageGroup}
                            onGroupStageRevert={stageDraftGroupRevert}
                            onReturn={() => onKeepDay(draft.day)}
                            onDiscard={() => {
                                if (request({ type: "discard" }))
                                    finish(proposals("discarded"));
                            }}
                            onReload={reading.reload}
                            onSent={(status) => {
                                apply({ type: "sent" });
                                finish(receipt(status));
                                void reloadAfterSave();
                            }}
                        />
                    )}
                    {historyTable}
                    {exportDownload && (
                        <div className="production-footer">
                            {exportDownload}
                        </div>
                    )}
                </>
            )}
        </section>
    );
}
