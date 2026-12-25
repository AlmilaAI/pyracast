"use client";
import { formatForecastReason } from "../forecast-notice";
import { useLocale, useTranslations } from "next-intl";
import { Fragment, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { Plant, PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError, UnconfirmedError } from "@/lib/api/errors";
import {
    ambiguousThousandsDot,
    scaleDecimal,
    unscaleDecimal,
    type ThousandsDotIssue,
} from "@/lib/format/number";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import {
    CapacityValueFields,
    decimalValue,
    exportLimitUnit,
    type CapacityValues,
} from "@/features/portfolio/capacity-value-fields";
import { ConfirmAction } from "@/ui/action";
import { ChangedFields } from "@/ui/changed-fields";
import {
    ActionForm,
    Field,
    formText,
    useFieldError,
    WriteFailure,
} from "@/ui/form";
import { Notice } from "@/ui/ui";
import {
    sameDisplayUnits,
    usePlantUnits,
    type DisplayUnits,
} from "@/ui/plant-units";
import { thousandsDotText } from "@/ui/thousands-dot-warning";
import {
    capacityOn,
    capacityEnd,
    canDeleteCapacity,
    capacityDeleteResult,
    sameCapacity,
    sameDeletion,
    stationCount,
    stationsHoldAc,
    type Capacity,
    type CapacityRow,
} from "./capacity-rows";
import { InForceLayout } from "./in-force-layout";

type Schemas = components["schemas"];
type Operation = Schemas["CapacityOperationInput"];
type Edits = Partial<CapacityValues & { inverter_station_count: string }>;
type Target = {
    row?: CapacityRow;
    day: string;
    shown: Capacity;
    edits: Edits;
    inputUnits?: DisplayUnits;
};
type Focus = "add" | "heading" | number;
type SavePlant = (plant: Plant) => void;

const capacityPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/capacity/";

export function CapacityList({
    plant,
    scope,
    timezone,
    productionStart,
    permitted,
    canEnterInverterCapacity,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    scope: PlantScope;
    timezone: string;
    productionStart: string;
    permitted: boolean;
    canEnterInverterCapacity: boolean;
    onSaved: SavePlant;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantCapacity");
    const common = useTranslations("Common");
    const [target, setTarget] = useState<Target | null>(null);
    const [focus, setFocus] = useState<Focus>();
    const [receipt, setReceipt] = useState<"saved" | "deleted">();
    const panel = useRef<HTMLElement>(null);
    const { capacity } = plant;
    const rows = capacity.rows;
    const active = permitted ? target : null;
    useEffect(() => {
        if (active || focus === undefined) return;
        const destination = panel.current?.querySelector<HTMLElement>(
            `[data-capacity-focus="${focus}"]`,
        );
        (
            destination ??
            panel.current?.querySelector<HTMLElement>(
                '[data-capacity-focus="add"]',
            )
        )?.focus();
    }, [active, focus]);

    function open(
        row?: CapacityRow,
        edits: Edits = {},
        inputUnits?: DisplayUnits,
    ) {
        setReceipt(undefined);
        setTarget({
            row,
            shown: capacity,
            day: row?.first_day ?? plantDay(timezone),
            edits,
            inputUnits,
        });
    }

    function close(destination: Focus) {
        setTarget(null);
        setFocus(destination);
    }

    const editor = active && (
        <CapacityEditor
            key={active.row?.entry ?? "new"}
            target={active}
            plant={plant}
            scope={scope}
            productionStart={productionStart}
            cancel={() => close(active.row?.entry ?? "add")}
            correct={open}
            update={onSaved}
            onChanged={onChanged}
            saved={(saved, day) => {
                onSaved(saved);
                setReceipt(day === undefined ? "deleted" : "saved");
                close(
                    saved.capacity.rows.find((row) => row.first_day === day)
                        ?.entry ?? "heading",
                );
                void onChanged();
            }}
        />
    );
    const replacesRow =
        active?.row && rows.some((row) => row.entry === active.row?.entry);
    const hasCurrent = rows.some((row) => row.state === "current");
    const reasons = plant.parameters?.forecast_reasons ?? [];
    const config = useTranslations("PlantConfiguration");
    const onboarding = useTranslations("PlantOnboarding");
    const language = useLocale();
    const notices = (target?: CapacityRow) =>
        reasons.map((reason) => {
            if (!reason.first_day) return null;
            const match = rows.find(
                (row) => row.first_day === reason.first_day,
            );
            if (match ? match !== target : target && target.state !== "current")
                return null;
            return (
                <p
                    key={reason.code}
                    className="field-warning capacity-layout-forecast-notice"
                >
                    {formatForecastReason(config, onboarding, reason, {
                        surface: "settings",
                        locale: language,
                        canWrite: canEnterInverterCapacity,
                        omitDatePrefix: !!match,
                    })}
                </p>
            );
        });

    return (
        <section className="panel capacity-panel" ref={panel}>
            <h2 tabIndex={-1} data-capacity-focus="heading">
                {t("title")}
            </h2>
            <div className="capacity-receipt" role="status">
                {receipt === "saved"
                    ? common("saved")
                    : receipt === "deleted"
                      ? t("deleted")
                      : ""}
            </div>
            {permitted && !active && (
                <button
                    type="button"
                    className="button secondary"
                    aria-expanded={false}
                    data-capacity-focus="add"
                    onClick={() => open()}
                >
                    {t("add")}
                </button>
            )}
            <div className="capacity-rows">
                {[
                    ...(editor && !replacesRow ? [editor] : []),
                    ...rows.map((row) =>
                        row.entry === active?.row?.entry ? (
                            editor
                        ) : (
                            <Fragment key={row.entry}>
                                <CapacityLine
                                    rows={rows}
                                    row={row}
                                    onOpen={
                                        permitted && !active
                                            ? () => open(row)
                                            : undefined
                                    }
                                />
                                {row.state === "current" ? (
                                    <InForceLayout
                                        row={row}
                                        notice={notices(row)}
                                    />
                                ) : (
                                    notices(row)
                                )}
                            </Fragment>
                        ),
                    ),
                    ...(!hasCurrent
                        ? [
                              <InForceLayout
                                  key="in-force-empty"
                                  row={undefined}
                                  notice={notices()}
                              />,
                          ]
                        : []),
                ]}
            </div>
        </section>
    );
}

function CapacityLine({
    rows,
    row,
    onOpen,
}: {
    rows: CapacityRow[];
    row: CapacityRow;
    onOpen?: () => void;
}) {
    const t = useTranslations("PlantCapacity");
    const format = useFormat();
    const units = usePlantUnits();
    const licensed = units.regime === "licensed";
    const limitUnit = exportLimitUnit(units);
    const date = format.longDay(row.first_day);
    const figures = {
        limit:
            row.export_limit_mw === null
                ? t("notKnown")
                : format.recordedQuantityScaled(
                      row.export_limit_mw,
                      limitUnit,
                      units.scale,
                  ),
        panels: format.recordedQuantityScaled(
            row.dc_capacity_mw,
            units.dc_power,
            units.scale,
        ),
    };
    const label =
        row.state === "past"
            ? t("past", { date, end: format.longDay(capacityEnd(rows, row)!) })
            : t(row.state === "current" ? "since" : "from", { date });

    const content = (
        <>
            <span className="capacity-period">
                <span>{label}</span>
                {row.state !== "past" && (
                    <span
                        className={
                            row.state === "planned" ? "tag tag-neutral" : "tag"
                        }
                    >
                        {t(row.state)}
                    </span>
                )}
            </span>
            <span>
                {row.inverter_station_count === null
                    ? t(licensed ? "licensedFigures" : "figures", figures)
                    : t(
                          licensed
                              ? "licensedFiguresWithStations"
                              : "figuresWithStations",
                          {
                              ...figures,
                              stations: row.inverter_station_count,
                          },
                      )}
            </span>
            {row.field_sources.inverter_capacity_mw === "derived" && (
                <span>
                    {t("filledInverterCapacity", {
                        power: format.recordedQuantityScaled(
                            row.inverter_capacity_mw,
                            units.ac_power,
                            units.scale,
                        ),
                    })}
                </span>
            )}
        </>
    );
    return onOpen ? (
        <button
            type="button"
            className="capacity-row"
            data-capacity-focus={row.entry}
            aria-expanded={false}
            onClick={onOpen}
        >
            {content}
            <span className="capacity-chevron" aria-hidden="true" />
        </button>
    ) : (
        <div className="capacity-row">{content}</div>
    );
}

type Attempt = {
    body: Operation;
    edits: Edits;
};

type Changed = { previous: CapacityRow; current: CapacityRow };
type Draft = Target & {
    dayEdited: boolean;
    inputUnits: DisplayUnits;
    conflict?: Changed | "deleted" | "nearby";
};
type Deletion = {
    base: Capacity;
    row: CapacityRow;
    opened: number;
    error?: unknown;
    changed?: "row" | "nearby";
};
type Confirming = Deletion & { kind: "confirm" };
type DeleteState =
    | { kind: "idle" }
    | { kind: "refused"; message: string }
    | Confirming
    | (Deletion & { kind: "sending"; submission: Submission });

function deletionOf(base: Capacity, row: CapacityRow, opened: number) {
    return { kind: "confirm", base, row, opened } as const;
}

// The preview and the revision sent always come from one list: a poll that changes the result
// while the question is open replaces both, but never under an unanswered delete, which repeats.
function following(
    deletion: Confirming,
    live: Capacity,
    refused: string,
): DeleteState {
    if (
        live.revision === deletion.opened ||
        deletion.error instanceof UnconfirmedError
    )
        return deletion;
    const row = live.rows.find(
        (candidate) => candidate.entry === deletion.row.entry,
    );
    if (!row || sameDeletion(deletion.base.rows, deletion.row, live.rows, row))
        return deletion;
    if (!canDeleteCapacity(live.rows, row))
        return { kind: "refused", message: refused };
    return {
        ...deletionOf(live, row, live.revision),
        changed: sameCapacity(deletion.row, row) ? "nearby" : "row",
    };
}

function capacityConflict(error: unknown, plantId: number): Plant | undefined {
    if (!(error instanceof ApiError) || error.code !== "capacity_entry_changed")
        return;
    const current = (error.body as Partial<Schemas["PlantConflict"]> | null)
        ?.current;
    if (current?.id === plantId && current.capacity) return current;
}

function CapacityEditor({
    target,
    plant,
    scope,
    productionStart,
    cancel,
    correct,
    update,
    onChanged,
    saved,
}: {
    target: Target;
    plant: Plant;
    scope: PlantScope;
    productionStart: string;
    cancel: () => void;
    correct: (row: CapacityRow, edits: Edits, inputUnits: DisplayUnits) => void;
    update: SavePlant;
    onChanged: () => Promise<unknown>;
    saved: (plant: Plant, day?: string) => void;
}) {
    const t = useTranslations("PlantCapacity");
    const labels = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const liveUnits = usePlantUnits();
    const [draft, setDraft] = useState<Draft>({
        ...target,
        dayEdited: false,
        inputUnits: target.inputUnits ?? plant.display_units,
    });
    const [attempt, setAttempt] = useState<Attempt>();
    const [confirmedDecimals, setConfirmedDecimals] = useState<
        Partial<Record<keyof CapacityValues, string>>
    >({});
    const [dotIssues, setDotIssues] = useState<
        Partial<Record<keyof CapacityValues, ThousandsDotIssue>>
    >({});
    const [deletion, setDeletion] = useState<DeleteState>({ kind: "idle" });
    const deleteRunning = useRef(false);
    const heading = useRef<HTMLHeadingElement>(null);
    const deleteButton = useRef<HTMLButtonElement>(null);
    const restoreDeleteFocus = useRef(false);
    const { row, shown, day, edits, conflict, dayEdited, inputUnits } = draft;
    const dirty = dayEdited || Object.keys(edits).length > 0;
    if (!dirty && !attempt && !sameDisplayUnits(inputUnits, liveUnits)) {
        setDraft({ ...draft, inputUnits: liveUnits });
    }
    const { revision } = shown;
    const question =
        deletion.kind === "confirm"
            ? following(deletion, plant.capacity, t("deleteRefused"))
            : deletion;
    const confirming =
        question.kind === "confirm" || question.kind === "sending";

    useEffect(() => heading.current?.focus(), []);
    useEffect(() => {
        if (!confirming && restoreDeleteFocus.current) {
            restoreDeleteFocus.current = false;
            deleteButton.current?.focus();
        }
    }, [confirming]);
    useSubmissionGuard(
        deletion.kind === "sending" ? deletion.submission : null,
    );
    useLeaveGuard(question.kind === "confirm");
    const inForce =
        attempt?.body.first_day === day && attempt.edits === edits
            ? attempt.body
            : (row ?? capacityOn(plant.capacity.rows, day));
    const exportSource =
        row ??
        capacityOn(plant.capacity.rows, day) ??
        plant.capacity.rows.at(-1);
    const lockedZeroExportLimit = exportSource?.export_limit_mw === 0;
    const unknownExportLimit = exportSource?.export_limit_mw === null;
    const limitOfDevice =
        plant.parameters?.measurement_basis === "ac_generation" &&
        plant.regime?.rows.find((r) => r.state === "current")
            ?.feeds_consumer_at_connection_point;
    const exportLimitHint = limitOfDevice
        ? labels("exportLimitDeviceHint")
        : unknownExportLimit
          ? labels("exportLimitUnknownHint")
          : undefined;
    const exportLimitReadOnly = lockedZeroExportLimit
        ? format.recordedQuantityScaled(0, inputUnits.power, inputUnits.scale)
        : undefined;
    const scaledEditable = (mw: number | null | undefined) =>
        format.editableDecimal(
            mw == null ? mw : scaleDecimal(mw, inputUnits.scale),
        );
    const initialValues: CapacityValues = {
        dc_capacity_mw: scaledEditable(inForce?.dc_capacity_mw),
        export_limit_mw: scaledEditable(inForce?.export_limit_mw),
    };
    const values: CapacityValues = {
        dc_capacity_mw: edits.dc_capacity_mw ?? initialValues.dc_capacity_mw,
        export_limit_mw: edits.export_limit_mw ?? initialValues.export_limit_mw,
    };
    const stations =
        edits.inverter_station_count ??
        String(inForce?.inverter_station_count ?? "");
    const duplicate = plant.capacity.rows.find(
        (candidate) =>
            candidate.first_day === day && candidate.entry !== row?.entry,
    );
    const shownRow = plant.capacity.rows.find(
        (candidate) => candidate.entry === row?.entry,
    );
    const deleteAllowed =
        question.kind !== "refused" &&
        !!shownRow &&
        canDeleteCapacity(plant.capacity.rows, shownRow);

    function operation(data: FormData): Operation {
        const count = stationCount(formText(data, "inverter_station_count"));
        const rawExportLimit = formText(data, "export_limit_mw");
        const parsedExportLimit = decimalValue(rawExportLimit);
        const parsedDc = decimalValue(formText(data, "dc_capacity_mw"));
        return {
            operation: row ? "correct" : "add",
            revision,
            ...(row && { entry: row.entry }),
            first_day: formText(data, "first_day"),
            export_limit_mw: lockedZeroExportLimit
                ? 0
                : exportLimitHint && parsedExportLimit === undefined
                  ? null
                  : parsedExportLimit === undefined ||
                      Number.isNaN(parsedExportLimit)
                    ? parsedExportLimit
                    : unscaleDecimal(parsedExportLimit, inputUnits.scale),
            dc_capacity_mw:
                parsedDc === undefined || Number.isNaN(parsedDc)
                    ? parsedDc
                    : unscaleDecimal(parsedDc, inputUnits.scale),
            inverter_station_count: count ?? null,
        };
    }
    const repeats = (data: FormData) =>
        !!attempt &&
        JSON.stringify(operation(data)) === JSON.stringify(attempt.body);

    // The row changed if it differs from any version the person saw, a polled delete target included.
    function rebase(current: Plant, ...seen: [CapacityRow, ...CapacityRow[]]) {
        const next = current.capacity.rows.find(
            (candidate) => candidate.entry === seen[0].entry,
        );
        const previous =
            next && seen.find((version) => !sameCapacity(version, next));
        update(current);
        setAttempt(undefined);
        // A changed row leaves nothing of the superseded draft that could be saved against it.
        setDraft(
            next && previous
                ? {
                      row: next,
                      shown: current.capacity,
                      day: next.first_day,
                      edits: {},
                      dayEdited: false,
                      inputUnits: current.display_units,
                      conflict: { previous, current: next },
                  }
                : {
                      ...draft,
                      shown: current.capacity,
                      row: next,
                      day: next && !dayEdited ? next.first_day : day,
                      conflict: next ? "nearby" : "deleted",
                  },
        );
        setDotIssues({});
        setConfirmedDecimals({});
        return { next, changed: !!previous };
    }

    async function save(data: FormData) {
        const rawDc = formText(data, "dc_capacity_mw");
        const rawExport = formText(data, "export_limit_mw");
        const dcDot = ambiguousThousandsDot(
            rawDc,
            inputUnits.scale,
            initialValues.dc_capacity_mw,
            confirmedDecimals.dc_capacity_mw,
            locale,
        );
        const exportDot = lockedZeroExportLimit
            ? null
            : ambiguousThousandsDot(
                  rawExport,
                  inputUnits.scale,
                  initialValues.export_limit_mw,
                  confirmedDecimals.export_limit_mw,
                  locale,
              );
        if (dcDot || exportDot) {
            const nextIssues: Partial<
                Record<keyof CapacityValues, ThousandsDotIssue>
            > = {};
            if (dcDot) nextIssues.dc_capacity_mw = dcDot;
            if (exportDot) nextIssues.export_limit_mw = exportDot;
            setDotIssues(nextIssues);
            const first = exportDot
                ? thousandsDotText(exportDot, inputUnits.power, format, labels)
                : thousandsDotText(dcDot!, inputUnits.dc_power, format, labels);
            throw new DisplayError(first);
        }
        setDotIssues({});
        const body = attempt && repeats(data) ? attempt.body : operation(data);
        try {
            const answer = await api.post(capacityPath, { path: scope, body });
            saved(answer, body.first_day);
        } catch (error) {
            setAttempt(
                error instanceof UnconfirmedError ? { body, edits } : undefined,
            );
            const current = capacityConflict(error, plant.id);
            if (current && row) {
                rebase(current, row);
                return;
            }
            if (error instanceof ApiError && error.fields.first_day)
                await onChanged();
            throw error;
        }
    }

    async function remove() {
        if (question.kind !== "confirm" || deleteRunning.current) return;
        deleteRunning.current = true;
        const own = submission();
        setDeletion({ ...question, kind: "sending", submission: own });
        try {
            const answer = await api.post(capacityPath, {
                path: scope,
                body: {
                    operation: "delete",
                    revision: question.base.revision,
                    entry: question.row.entry,
                },
            });
            own.confirm();
            saved(answer);
        } catch (error) {
            const current = capacityConflict(error, plant.id);
            if (current) {
                const { next, changed } = rebase(
                    current,
                    row ?? question.row,
                    question.row,
                );
                if (!next) {
                    own.confirm();
                    saved(current);
                } else if (canDeleteCapacity(current.capacity.rows, next)) {
                    setDeletion({
                        ...deletionOf(
                            current.capacity,
                            next,
                            current.capacity.revision,
                        ),
                        changed: changed ? "row" : "nearby",
                    });
                } else {
                    setDeletion({
                        kind: "refused",
                        message: t("deleteRefused"),
                    });
                }
            } else if (error instanceof ApiError && error.fields.entry) {
                await onChanged();
                setDeletion({ kind: "refused", message: error.fields.entry });
            } else {
                setDeletion({ ...question, error });
            }
        } finally {
            deleteRunning.current = false;
        }
    }

    const show = (
        version: CapacityRow,
        field:
            | "first_day"
            | "export_limit_mw"
            | "dc_capacity_mw"
            | "inverter_station_count",
    ) => {
        if (field === "first_day") return format.longDay(version.first_day);
        if (field === "inverter_station_count")
            return format.recorded(version.inverter_station_count);
        if (field === "export_limit_mw" && version.export_limit_mw === null)
            return t("notKnown");
        return format.recordedScaled(version[field], liveUnits.scale);
    };
    const changes =
        typeof conflict === "object"
            ? (
                  [
                      ["first_day", t("day")],
                      [
                          "export_limit_mw",
                          labels(
                              liveUnits.regime === "licensed"
                                  ? "licensedPowerLabel"
                                  : "exportLimitLabel",
                              { unit: exportLimitUnit(liveUnits) },
                          ),
                      ],
                      [
                          "dc_capacity_mw",
                          labels("dcCapacityLabel", {
                              unit: liveUnits.dc_power,
                          }),
                      ],
                      ["inverter_station_count", t("stationCount")],
                  ] as const
              ).flatMap(([field, label]) =>
                  conflict.previous[field] === conflict.current[field]
                      ? []
                      : [
                            {
                                field,
                                label,
                                before: show(conflict.previous, field),
                                after: show(conflict.current, field),
                            },
                        ],
              )
            : [];
    return (
        <div className="capacity-editor">
            <h3 ref={heading} tabIndex={-1}>
                {row ? t("correct") : t("change")}
            </h3>
            {confirming ? (
                <ConfirmAction
                    key={question.base.revision}
                    label={t("deleteQuestion")}
                    cancel={t("cancel")}
                    confirm={
                        question.error instanceof UnconfirmedError
                            ? t("sendAgain")
                            : t("delete")
                    }
                    confirming={t("deleting")}
                    pending={question.kind === "sending"}
                    onCancel={() => {
                        restoreDeleteFocus.current = true;
                        setDeletion({ kind: "idle" });
                    }}
                    onConfirm={() => void remove()}
                >
                    <p>{t("deleteQuestion")}</p>
                    {question.changed && (
                        <p>
                            {t(
                                question.changed === "row"
                                    ? "deleteChanged"
                                    : "deleteNearby",
                            )}
                        </p>
                    )}
                    {question.error !== undefined && (
                        <WriteFailure error={question.error} />
                    )}
                    <DeleteResult base={question.base} row={question.row} />
                </ConfirmAction>
            ) : (
                <ActionForm
                    key={revision}
                    submit={t("save")}
                    repeatSubmit={t("sendAgain")}
                    onSubmit={save}
                    attempt={attempt ? { repeats } : null}
                    unsaved={dayEdited || Object.keys(edits).length > 0}
                    success={null}
                    actions={
                        <>
                            <button
                                type="button"
                                className="button secondary"
                                onClick={cancel}
                            >
                                {t("cancel")}
                            </button>
                            {deleteAllowed && row && (
                                <button
                                    ref={deleteButton}
                                    type="button"
                                    className="button secondary"
                                    onClick={() =>
                                        setDeletion(
                                            deletionOf(
                                                shown,
                                                row,
                                                plant.capacity.revision,
                                            ),
                                        )
                                    }
                                >
                                    {t("delete")}
                                </button>
                            )}
                        </>
                    }
                >
                    {liveUnits.scale !== inputUnits.scale && (
                        <Notice>
                            {labels("unitChangedDuringEdit", {
                                current: liveUnits.power,
                                form: inputUnits.power,
                            })}
                        </Notice>
                    )}
                    {conflict && (
                        <Notice focus>
                            <p>
                                {t(
                                    conflict === "deleted"
                                        ? "changedDeleted"
                                        : conflict === "nearby"
                                          ? "changedNearby"
                                          : "changed",
                                )}
                            </p>
                            {changes.length > 0 && (
                                <ChangedFields changes={changes} />
                            )}
                        </Notice>
                    )}
                    {question.kind === "refused" && (
                        <Notice error focus>
                            {question.message}
                        </Notice>
                    )}
                    <div className="form-grid">
                        <CapacityDayField
                            day={day}
                            productionStart={productionStart}
                            onChange={(day) =>
                                setDraft({ ...draft, dayEdited: true, day })
                            }
                            correct={
                                duplicate
                                    ? () =>
                                          correct(duplicate, edits, inputUnits)
                                    : undefined
                            }
                        />
                        <CapacityValueFields
                            values={values}
                            units={inputUnits}
                            initialValues={initialValues}
                            confirmedDecimals={confirmedDecimals}
                            dotIssues={dotIssues}
                            exportLimitReadOnly={exportLimitReadOnly}
                            exportLimitHint={exportLimitHint}
                            onChange={(field, value) => {
                                setDotIssues((prev) => ({
                                    ...prev,
                                    [field]: undefined,
                                }));
                                setConfirmedDecimals((prev) => ({
                                    ...prev,
                                    [field]: undefined,
                                }));
                                setDraft({
                                    ...draft,
                                    edits: { ...edits, [field]: value },
                                });
                            }}
                            onConfirmDecimal={(field, typed) => {
                                setConfirmedDecimals((prev) => ({
                                    ...prev,
                                    [field]: typed,
                                }));
                                setDotIssues((prev) => ({
                                    ...prev,
                                    [field]: undefined,
                                }));
                            }}
                        />
                        <StationCountField
                            value={stations}
                            hint={
                                stationsHoldAc(row)
                                    ? labels("stationAcClearedHint")
                                    : undefined
                            }
                            onChange={(text) =>
                                setDraft({
                                    ...draft,
                                    edits: {
                                        ...edits,
                                        inverter_station_count: text,
                                    },
                                })
                            }
                        />
                    </div>
                </ActionForm>
            )}
        </div>
    );
}

function CapacityDayField({
    day,
    productionStart,
    onChange,
    correct,
}: {
    day: string;
    productionStart: string;
    onChange: (day: string) => void;
    correct?: () => void;
}) {
    const t = useTranslations("PlantCapacity");
    const error = useFieldError("first_day");
    return (
        <div className="capacity-day">
            <Field
                label={t("day")}
                name="first_day"
                type="date"
                value={day}
                min={productionStart}
                required
                hint={correct && !error ? t("duplicate") : undefined}
                onChange={(event) => onChange(event.currentTarget.value)}
            />
            {correct && (
                <button
                    type="button"
                    className="button secondary"
                    onClick={correct}
                >
                    {t("correctDuplicate")}
                </button>
            )}
        </div>
    );
}

function StationCountField({
    value,
    hint,
    onChange,
}: {
    value: string;
    hint?: string;
    onChange: (text: string) => void;
}) {
    const t = useTranslations("PlantCapacity");
    const input = useRef<HTMLInputElement>(null);
    const [blocked, setBlocked] = useState(false);
    const refusal =
        stationCount(value) === undefined ? t("stationCountRange") : "";
    useLayoutEffect(() => input.current?.setCustomValidity(refusal), [refusal]);
    return (
        <Field
            ref={input}
            label={t("stationCount")}
            name="inverter_station_count"
            inputMode="numeric"
            value={value}
            hint={hint}
            feedback={
                blocked && refusal
                    ? { message: refusal, status: "invalid" }
                    : undefined
            }
            onChange={(event) => onChange(event.currentTarget.value)}
            onInvalid={() => setBlocked(true)}
        />
    );
}

function DeleteResult({ base, row }: { base: Capacity; row: CapacityRow }) {
    const t = useTranslations("PlantCapacity");
    const format = useFormat();
    const units = usePlantUnits();
    const result = capacityDeleteResult(base.rows, row);
    const start = format.longDay(result.firstDay);
    if (result.kind === "gap")
        return (
            <p>
                {t("deleteGap", { start, end: format.longDay(result.lastDay) })}
            </p>
        );
    const licensed = units.regime === "licensed";
    const figures = {
        date: start,
        limit:
            result.exportLimit === null
                ? t("notKnown")
                : format.recordedQuantityScaled(
                      result.exportLimit,
                      exportLimitUnit(units),
                      units.scale,
                  ),
        panels: format.recordedQuantityScaled(
            result.panelCapacity,
            units.dc_power,
            units.scale,
        ),
    };
    return (
        <>
            <p>
                {result.stations === null
                    ? t(
                          licensed
                              ? "licensedDeleteContinues"
                              : "deleteContinues",
                          figures,
                      )
                    : t(
                          licensed
                              ? "licensedDeleteContinuesWithStations"
                              : "deleteContinuesWithStations",
                          {
                              ...figures,
                              stations: result.stations,
                          },
                      )}
            </p>
            {result.mergedDay && (
                <p>
                    {t("deleteMerged", {
                        date: format.longDay(result.mergedDay),
                    })}
                </p>
            )}
        </>
    );
}
