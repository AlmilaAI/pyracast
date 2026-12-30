"use client";
import { useEffect, useId, useRef } from "react";
import { useLocale, useTranslations } from "next-intl";
import {
    ambiguousThousandsDot,
    formatEnergyUnitEquivalent,
} from "@/lib/format/number";
import { localHourBounds, plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { QUALITIES, qualityOf, revertOutcome } from "@/lib/production";
import type { Vocabulary } from "@/lib/vocabulary";
import { UnconfirmedError } from "@/lib/api/errors";
import { ControlField, UnconfirmedNotice, WriteFailure } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { useGroupRemovalText, useRevertOutcomeText } from "@/ui/revert-outcome";
import { ThousandsDotWarning } from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    energyValue,
    fitsDecimals,
    isThousandsDotIssue,
    isTypedValueIssue,
    type Draft,
    type Editor,
    type Interval,
} from "./model";
import { energyUntouched, repeatsAttempt } from "./screen";

export type DraftChange = Partial<Pick<Draft, "energy" | "quality">>;

export function IntervalEditor({
    row,
    basis,
    timezone,
    editor,
    intervalLabel,
    canManage,
    canSet,
    groupRevert,
    draftCoverageRefused = false,
    staged,
    saving,
    onChange,
    onConfirmDecimal,
    onSave,
    onGroupRevertPreview,
    onGroupRevertConfirm,
    onGroupStageRevert,
    onCancel,
    onReload,
}: {
    row: Interval;
    basis?: Vocabulary["MeasurementBasis"];
    timezone: string;
    editor: Exclude<Editor, { status: "closed" }>;
    intervalLabel: (bounds: Pick<Interval, "starts_at" | "ends_at">) => string;
    canManage: boolean;
    canSet: boolean;
    groupRevert: {
        hour: Pick<Interval, "starts_at" | "ends_at">;
        rows: Interval[];
    } | null;
    draftCoverageRefused?: boolean;
    staged: boolean;
    saving: boolean;
    onChange: (change: DraftChange) => void;
    onConfirmDecimal: (value: string) => void;
    onSave: (action: "set" | "revert", confirmImplausible?: boolean) => void;
    onGroupRevertPreview: (rows: Interval[]) => void;
    onGroupRevertConfirm: () => void;
    onGroupStageRevert?: (rows: Interval[]) => void;
    onCancel: () => void;
    onReload: () => void;
}) {
    const t = useTranslations("ProductionHistory");
    const proposals = useTranslations("ChangeRequests");
    const configText = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const units = usePlantUnits();
    const label = useLabel();
    const revertText = useRevertOutcomeText(units);
    const groupRemoval = useGroupRemovalText(units);
    const energyRef = useRef<HTMLInputElement>(null);
    const revertRef = useRef<HTMLButtonElement>(null);
    const confirmGroupRef = useRef<HTMLButtonElement>(null);
    const isGroupPreviewing = editor.status === "group_revert_previewing";
    const isGroupReady = editor.status === "group_revert_ready";
    const isGroupSaving = editor.status === "group_revert_saving";
    const inGroupFlow = isGroupPreviewing || isGroupReady || isGroupSaving;
    useEffect(() => {
        (canSet ? energyRef.current : revertRef.current)?.focus();
    }, [canSet]);
    useEffect(() => {
        if (isGroupReady) confirmGroupRef.current?.focus();
    }, [isGroupReady]);
    const scale = editor.unit === "kWh" ? 1000 : 1;
    const untouched = energyUntouched(editor);
    const dotPending = untouched
        ? null
        : ambiguousThousandsDot(
              editor.energy,
              scale,
              editor.opened.energy,
              editor.confirmedDecimal,
              locale,
          );
    const equivalentHint = (() => {
        if (dotPending !== null) return undefined;
        if (untouched) {
            return editor.preservedEnergyMwh > 0
                ? `= ${formatEnergyUnitEquivalent(locale, editor.preservedEnergyMwh, "MWh", editor.unit, editor.decimals)}`
                : undefined;
        }
        const typed = energyValue(editor.energy);
        return typed != null && typed > 0
            ? `= ${formatEnergyUnitEquivalent(locale, typed, editor.unit, editor.unit, editor.decimals)}`
            : undefined;
    })();
    const serverFailure =
        editor.status === "failed" && !isTypedValueIssue(editor.issue);
    const isRevertCoverageRefusal =
        serverFailure &&
        typeof editor.issue === "object" &&
        "partialHourCoverage" in editor.issue &&
        editor.issue.partialHourCoverage === true &&
        editor.issue.action === "revert";
    // A failure ends the editor's writes until an edit or a reload, unless a write is still outstanding.
    const blocked =
        saving || (canManage && editor.status === "failed" && !editor.attempt);
    const day = format.longDay(plantDay(timezone, 0, new Date(row.starts_at)));
    const interval = intervalLabel(row);
    const energyLabel =
        row.other_basis_observations.length > 0 && basis
            ? t("edit_energy_basis", {
                  day,
                  interval,
                  unit: editor.unit,
                  basis: label("MeasurementBasis", basis),
              })
            : t("edit_energy", { day, interval, unit: editor.unit });
    const outcome = revertOutcome(editor.revertEffective, row);
    const consequenceId = useId();
    const rowDuration = Date.parse(row.ends_at) - Date.parse(row.starts_at);
    const hasLongerProvider =
        row.provider_originals.some(
            (original) =>
                Date.parse(original.ends_at) - Date.parse(original.starts_at) >
                rowDuration,
        ) && (row.revert_effective?.intervals.length ?? 0) === 0;
    const singleOutcome = hasLongerProvider ? null : outcome;
    const directGroupRevert =
        groupRevert !== null &&
        (canManage
            ? row.can_revert &&
              editor.attempt?.action !== "revert" &&
              hasLongerProvider
            : row.can_propose_revert &&
              (hasLongerProvider || draftCoverageRefused));
    const fallbackGroupRevert =
        canManage &&
        row.can_revert &&
        groupRevert !== null &&
        !directGroupRevert &&
        isRevertCoverageRefusal;
    const groupRemoveLabel = groupRevert
        ? groupRevert.rows.length === 2
            ? t("remove_hour_halves", { hour: intervalLabel(groupRevert.hour) })
            : t("remove_hour_entered", {
                  count: groupRevert.rows.length,
                  hour: intervalLabel(groupRevert.hour),
              })
        : "";
    const groupHour =
        groupRevert?.hour ??
        ((isGroupReady || isGroupSaving) && editor.groupRows[0]
            ? localHourBounds(editor.groupRows[0].starts_at, timezone)
            : null) ??
        row;
    const groupHourLabel = intervalLabel(groupHour);
    const groupConsequence =
        isGroupReady || isGroupSaving
            ? revertOutcome(editor.groupOutcome, groupHour)
            : null;
    const canRevertRow = canManage
        ? row.can_revert || editor.attempt?.action === "revert"
        : row.can_propose_revert;
    return (
        <form
            className="production-row-editor"
            onSubmit={(event) => {
                event.preventDefault();
                if (canSet && !inGroupFlow) onSave("set");
            }}
        >
            {canSet && !inGroupFlow && units.energy !== editor.unit && (
                <Notice>
                    {configText("unitChangedDuringEdit", {
                        current: units.energy,
                        form: editor.unit,
                    })}
                </Notice>
            )}
            {(!canSet || inGroupFlow) && (
                <p className="fine">
                    {day} · {inGroupFlow ? groupHourLabel : interval}
                </p>
            )}
            {canSet && !inGroupFlow && (
                <>
                    <ControlField label={energyLabel} hint={equivalentHint}>
                        {(describedBy) => (
                            <input
                                inputMode={
                                    editor.decimals === 0
                                        ? "numeric"
                                        : "decimal"
                                }
                                ref={energyRef}
                                value={editor.energy}
                                disabled={saving || isGroupReady}
                                aria-describedby={describedBy}
                                onChange={(event) =>
                                    onChange({ energy: event.target.value })
                                }
                            />
                        )}
                    </ControlField>
                    <ControlField label={t("quality")}>
                        <select
                            value={editor.quality}
                            disabled={saving || isGroupReady}
                            onChange={(event) =>
                                onChange({
                                    quality: qualityOf(event.target.value),
                                })
                            }
                        >
                            {QUALITIES.map((quality) => (
                                <option key={quality} value={quality}>
                                    {label("ObservationQuality", quality)}
                                </option>
                            ))}
                        </select>
                    </ControlField>
                </>
            )}
            {!inGroupFlow && (
                <div className="button-group">
                    {canSet && (
                        <button
                            className="button"
                            type="submit"
                            disabled={blocked}
                        >
                            {saving
                                ? t("saving")
                                : canManage
                                  ? t("save")
                                  : staged
                                    ? proposals("updateInRequest")
                                    : proposals("addToRequest")}
                        </button>
                    )}
                    <button
                        className="button secondary"
                        type="button"
                        disabled={saving}
                        onClick={onCancel}
                    >
                        {t("cancel")}
                    </button>
                </div>
            )}
            {!inGroupFlow &&
                canRevertRow &&
                (directGroupRevert && groupRevert ? (
                    <button
                        ref={!canSet ? revertRef : undefined}
                        className="button secondary"
                        type="button"
                        disabled={blocked}
                        onClick={() =>
                            canManage
                                ? onGroupRevertPreview(groupRevert.rows)
                                : onGroupStageRevert?.(groupRevert.rows)
                        }
                    >
                        {groupRemoveLabel}
                    </button>
                ) : (
                    <>
                        <button
                            ref={!canSet ? revertRef : undefined}
                            className="button secondary"
                            type="button"
                            disabled={blocked}
                            aria-label={t("remove_correction_interval", {
                                interval,
                            })}
                            aria-describedby={
                                singleOutcome ? consequenceId : undefined
                            }
                            onClick={() => onSave("revert")}
                        >
                            {t("remove_correction")}
                        </button>
                        {singleOutcome && (
                            <p className="fine" id={consequenceId}>
                                {revertText(singleOutcome, intervalLabel)}
                            </p>
                        )}
                    </>
                ))}
            {isGroupPreviewing && (
                <p className="fine" role="status">
                    {t("previewing_remove_hour")}
                </p>
            )}
            {(isGroupReady || isGroupSaving) && (
                <>
                    {groupConsequence && (
                        <p className="fine">
                            {groupRemoval.confirmation(
                                groupHourLabel,
                                groupConsequence,
                                intervalLabel,
                            )}
                        </p>
                    )}
                    <div className="button-group">
                        <button
                            ref={confirmGroupRef}
                            className="button"
                            type="button"
                            disabled={isGroupSaving}
                            onClick={onGroupRevertConfirm}
                        >
                            {isGroupSaving
                                ? t("saving")
                                : t("confirm_remove_hour", {
                                      count: editor.groupRows.length,
                                      hour: groupHourLabel,
                                  })}
                        </button>
                        <button
                            className="button secondary"
                            type="button"
                            disabled={isGroupSaving}
                            onClick={onCancel}
                        >
                            {t("cancel")}
                        </button>
                    </div>
                </>
            )}
            {editor.attempt && (
                <UnconfirmedNotice
                    repeatable={canManage && !saving && repeatsAttempt(editor)}
                />
            )}
            {editor.status === "failed" &&
                (editor.issue === "invalid_energy" ? (
                    <Notice error>
                        {t("invalid_energy", { unit: editor.unit })}
                    </Notice>
                ) : editor.issue === "too_many_decimals" ? (
                    <Notice error>
                        {editor.decimals === 0
                            ? t("whole_energy_only")
                            : t("too_many_decimals", {
                                  decimals: editor.decimals,
                              })}
                    </Notice>
                ) : isThousandsDotIssue(editor.issue) ? (
                    <ThousandsDotWarning
                        issue={editor.issue}
                        unit={editor.unit}
                        decimals={editor.decimals}
                        allowDecimal={
                            editor.issue.kind === "single_dot" ||
                            editor.issue.kind === "single_comma"
                                ? fitsDecimals(
                                      String(editor.issue.decimal),
                                      editor.decimals,
                                  )
                                : true
                        }
                        onUseWhole={(whole) => onChange({ energy: whole })}
                        onConfirm={onConfirmDecimal}
                    />
                ) : (
                    <>
                        {editor.issue.error instanceof UnconfirmedError ? (
                            !editor.attempt && (
                                <UnconfirmedNotice repeatable={false} />
                            )
                        ) : (
                            <WriteFailure error={editor.issue.error} />
                        )}
                        {editor.issue.implausible && (
                            <button
                                className="button"
                                type="button"
                                onClick={() => onSave("set", true)}
                            >
                                {t("save_implausible")}
                            </button>
                        )}
                        {fallbackGroupRevert && groupRevert && (
                            <button
                                className="button secondary"
                                type="button"
                                onClick={() =>
                                    onGroupRevertPreview(groupRevert.rows)
                                }
                            >
                                {groupRemoveLabel}
                            </button>
                        )}
                    </>
                ))}
            {!saving &&
                ((serverFailure && !isRevertCoverageRefusal) ||
                    Boolean(editor.attempt)) && (
                    <button
                        className="button secondary"
                        type="button"
                        onClick={onReload}
                    >
                        {t("reload_values")}
                    </button>
                )}
        </form>
    );
}
