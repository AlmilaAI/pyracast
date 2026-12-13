"use client";
import { useEffect, useId, useRef } from "react";
import { useTranslations } from "next-intl";
import {
    ambiguousThousandsDot,
    otherUnitEquivalent,
} from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { QUALITIES, qualityOf, revertOutcome } from "@/lib/production";
import { UnconfirmedError } from "@/lib/api/errors";
import { ControlField, UnconfirmedNotice, WriteFailure } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { useRevertOutcomeText } from "@/ui/revert-outcome";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    energyValue,
    isThousandsDotIssue,
    type Draft,
    type Editor,
    type Interval,
} from "./model";
import { repeatsAttempt } from "./screen";

export type DraftChange = Partial<Pick<Draft, "energy" | "quality">>;

export function IntervalEditor({
    row,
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
    const format = useFormat();
    const units = usePlantUnits();
    const label = useLabel();
    const revertText = useRevertOutcomeText(units);
    const energyRef = useRef<HTMLInputElement>(null);
    useEffect(() => energyRef.current?.focus(), []);
    const scale = editor.unit === "kWh" ? 1000 : 1;
    const dotPending = ambiguousThousandsDot(
        editor.energy,
        scale,
        editor.opened.energy,
        editor.confirmedDecimal,
    );
    const equivalent =
        dotPending === null
            ? otherUnitEquivalent(energyValue(editor.energy), editor.unit)
            : null;
    // A failure ends the editor's writes until an edit or a reload, unless a write is still outstanding.
    const blocked =
        saving || (canManage && editor.status === "failed" && !editor.attempt);
    const interval = intervalLabel(row);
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
            <ControlField
                label={t("edit_energy", { interval, unit: editor.unit })}
                hint={
                    equivalent
                        ? `= ${format.recordedQuantity(equivalent.value, equivalent.unit)}`
                        : undefined
                }
            >
                {(describedBy) => (
                    <input
                        inputMode="decimal"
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
                ) : isThousandsDotIssue(editor.issue) ? (
                    <>
                        <Notice error>
                            {editor.issue.kind === "multi_dot"
                                ? configText("multiDotThousands", {
                                      typed: editor.issue.typed,
                                      whole: editor.issue.whole,
                                  })
                                : configText("ambiguousThousandsDot", {
                                      typed: editor.issue.typed,
                                      whole: editor.issue.whole,
                                      decimal: format.recorded(
                                          editor.issue.decimal,
                                      ),
                                      unit: editor.unit,
                                  })}
                        </Notice>
                        {editor.issue.kind === "single_dot" && (
                            <button
                                className="button secondary"
                                type="button"
                                onClick={() =>
                                    onConfirmDecimal(
                                        isThousandsDotIssue(editor.issue)
                                            ? editor.issue.typed
                                            : "",
                                    )
                                }
                            >
                                {configText("confirmDecimalValue", {
                                    decimal: format.recorded(
                                        editor.issue.decimal,
                                    ),
                                    unit: editor.unit,
                                })}
                            </button>
                        )}
                    </>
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
            {(editor.status === "failed" ||
                (editor.status === "editing" && editor.attempt)) && (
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
