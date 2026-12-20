"use client";
import { useEffect, useId, useRef } from "react";
import { useLocale, useTranslations } from "next-intl";
import {
    ambiguousThousandsDot,
    formatEnergyUnitEquivalent,
} from "@/lib/format/number";
import { QUALITIES, qualityOf, revertOutcome } from "@/lib/production";
import type { Vocabulary } from "@/lib/vocabulary";
import { UnconfirmedError } from "@/lib/api/errors";
import { ControlField, UnconfirmedNotice, WriteFailure } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { useRevertOutcomeText } from "@/ui/revert-outcome";
import { ThousandsDotWarning } from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    energyValue,
    fitsDecimals,
    isThousandsDotIssue,
    type Draft,
    type Editor,
    type Interval,
} from "./model";
import { energyUntouched, repeatsAttempt } from "./screen";

export type DraftChange = Partial<Pick<Draft, "energy" | "quality">>;

export function IntervalEditor({
    row,
    basis,
    editor,
    intervalLabel,
    canManage,
    staged,
    saving,
    onChange,
    onConfirmDecimal,
    onSave,
    onCancel,
    onReload,
}: {
    row: Interval;
    basis?: Vocabulary["MeasurementBasis"];
    editor: Exclude<Editor, { status: "closed" }>;
    intervalLabel: (bounds: Pick<Interval, "starts_at" | "ends_at">) => string;
    canManage: boolean;
    staged: boolean;
    saving: boolean;
    onChange: (change: DraftChange) => void;
    onConfirmDecimal: (value: string) => void;
    onSave: (action: "set" | "revert", confirmImplausible?: boolean) => void;
    onCancel: () => void;
    onReload: () => void;
}) {
    const t = useTranslations("ProductionHistory");
    const proposals = useTranslations("ChangeRequests");
    const configText = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const units = usePlantUnits();
    const label = useLabel();
    const revertText = useRevertOutcomeText(units);
    const energyRef = useRef<HTMLInputElement>(null);
    useEffect(() => energyRef.current?.focus(), []);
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
        editor.status === "failed" &&
        editor.issue !== "invalid_energy" &&
        editor.issue !== "too_many_decimals" &&
        !isThousandsDotIssue(editor.issue);
    // A failure ends the editor's writes until an edit or a reload, unless a write is still outstanding.
    const blocked =
        saving || (canManage && editor.status === "failed" && !editor.attempt);
    const interval = intervalLabel(row);
    const energyLabel =
        row.other_basis_observations.length > 0 && basis
            ? t("edit_energy_basis", {
                  interval,
                  unit: editor.unit,
                  basis: label("MeasurementBasis", basis),
              })
            : t("edit_energy", { interval, unit: editor.unit });
    const outcome = revertOutcome(editor.revertEffective, row);
    const consequenceId = useId();
    return (
        <form
            className="production-row-editor"
            onSubmit={(event) => {
                event.preventDefault();
                onSave("set");
            }}
        >
            {units.energy !== editor.unit && (
                <Notice>
                    {configText("unitChangedDuringEdit", {
                        current: units.energy,
                        form: editor.unit,
                    })}
                </Notice>
            )}
            <ControlField label={energyLabel} hint={equivalentHint}>
                {(describedBy) => (
                    <input
                        inputMode={
                            editor.decimals === 0 ? "numeric" : "decimal"
                        }
                        ref={energyRef}
                        value={editor.energy}
                        disabled={saving}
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
                    disabled={saving}
                    onChange={(event) =>
                        onChange({ quality: qualityOf(event.target.value) })
                    }
                >
                    {QUALITIES.map((quality) => (
                        <option key={quality} value={quality}>
                            {label("ObservationQuality", quality)}
                        </option>
                    ))}
                </select>
            </ControlField>
            <div className="button-group">
                <button className="button" type="submit" disabled={blocked}>
                    {saving
                        ? t("saving")
                        : canManage
                          ? t("save")
                          : staged
                            ? proposals("updateInRequest")
                            : proposals("addToRequest")}
                </button>
                <button
                    className="button secondary"
                    type="button"
                    disabled={saving}
                    onClick={onCancel}
                >
                    {t("cancel")}
                </button>
            </div>
            {(canManage
                ? row.can_revert || editor.attempt?.action === "revert"
                : row.can_propose_revert) && (
                <>
                    <button
                        className="button secondary"
                        type="button"
                        disabled={blocked}
                        aria-label={t("remove_correction_interval", {
                            interval,
                        })}
                        aria-describedby={outcome ? consequenceId : undefined}
                        onClick={() => onSave("revert")}
                    >
                        {t("remove_correction")}
                    </button>
                    {outcome && (
                        <p className="fine" id={consequenceId}>
                            {revertText(outcome, intervalLabel)}
                        </p>
                    )}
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
                            ? t("whole_energy_only", { unit: editor.unit })
                            : t("too_many_decimals", {
                                  decimals: editor.decimals,
                                  unit: editor.unit,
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
                        {!(editor.issue.error instanceof UnconfirmedError) && (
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
                    </>
                ))}
            {!saving && (serverFailure || Boolean(editor.attempt)) && (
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
