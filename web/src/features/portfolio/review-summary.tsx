"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    Fragment,
    useEffect,
    useId,
    useImperativeHandle,
    useRef,
    useState,
    type ReactNode,
    type Ref,
} from "react";
import { displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { ContactText } from "@/ui/contact-email";
import { ThousandsDotWarning } from "@/ui/thousands-dot-warning";
import {
    formatForecastReason,
    sufficientFileRequest,
    type ForecastReason,
} from "@/features/plant/forecast-notice";
import type { PreviewState } from "./registration-state";
import {
    measurementPointKey,
    useTechnicalAssumptions,
} from "./technical-assumptions";
import { decimalValue } from "./decimal";
import { normalizeEic } from "@/lib/eic";
import {
    REGISTRATION_ANSWER_ROW_ORDER,
    REGISTRATION_ASSUMED_ROW_ORDER,
    registrationRowLabels,
    type RegistrationSummaryRowKey,
} from "./registration-summary-rows";
import type {
    DraftAnswers,
    DraftOverride,
    PowerUnit,
    ReviewCorrections,
} from "./registration-draft";
import {
    ambiguousPower,
    decimalPowerText,
    powerInUnit,
    powerToMw,
    type OnboardingStep,
} from "./onboarding-steps";

const UNLICENSED_TECHNICAL_ROWS = ["seller", "grid_level"] as const;
const UNLICENSED_ASSUMED_ROWS = REGISTRATION_ASSUMED_ROW_ORDER.filter(
    (key) => key !== "seller" && key !== "grid_level",
);

type PreviewOutput = components["schemas"]["RegistrationPreviewOutput"];
type PreviewArray = components["schemas"]["CapacityArrayOutput"];

type Direction = PreviewOutput["directions"][number];

function InlineNumberEditor({
    ref,
    name,
    ariaLabel,
    cancelSubject,
    unit,
    value,
    describedBy,
    error,
    readings,
    onChange,
    onSave,
    onCancel,
}: {
    ref: Ref<HTMLInputElement>;
    name: string;
    ariaLabel: string;
    cancelSubject: string;
    unit: string;
    value: string;
    describedBy?: string;
    error?: string;
    readings?: ReactNode;
    onChange: (value: string) => void;
    onSave: () => void;
    onCancel: () => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <div className="review-inline-edit">
            <div className="field">
                <div className="input-with-unit">
                    <input
                        ref={ref}
                        type="text"
                        inputMode="decimal"
                        name={name}
                        aria-label={ariaLabel}
                        aria-describedby={describedBy}
                        value={value}
                        onChange={(event) =>
                            onChange(event.currentTarget.value)
                        }
                        onKeyDown={(event) => {
                            if (event.key !== "Enter") return;
                            event.preventDefault();
                            onSave();
                        }}
                    />
                    <span className="input-unit" aria-hidden="true">
                        {unit}
                    </span>
                </div>
            </div>
            <div className="button-group">
                <button
                    type="button"
                    className="button secondary"
                    onClick={onSave}
                >
                    {t("save")}
                </button>
                <button
                    type="button"
                    className="text-button"
                    aria-label={t("actionSubject", {
                        action: t("cancel"),
                        subject: cancelSubject,
                    })}
                    onClick={onCancel}
                >
                    {t("cancel")}
                </button>
            </div>
            {error &&
                (readings ?? (
                    <span className="field-error" role="alert">
                        {error}
                    </span>
                ))}
        </div>
    );
}

type OpenEditor = (
    | { kind: "tilt"; position: number; text: string }
    | { kind: "direction"; position: number; choice: Direction }
    | { kind: "share"; firstPercent: string }
    | { kind: "inverter"; text: string }
) & { edited?: true; error?: string; refusals?: number };

export type ReviewEditor = { kind: "none" } | OpenEditor;

function editorRow(editor: OpenEditor): string {
    return editor.kind === "share" || editor.kind === "inverter"
        ? editor.kind
        : `${editor.kind}:${editor.position}`;
}

function withOverride(
    overrides: readonly DraftOverride[],
    position: number,
    change: Omit<DraftOverride, "position">,
): DraftOverride[] {
    return [
        ...overrides.filter((item) => item.position !== position),
        {
            ...overrides.find((item) => item.position === position),
            position,
            ...change,
        },
    ];
}

function editedOverrides(
    editor: Exclude<OpenEditor, { kind: "inverter" }>,
    overrides: readonly DraftOverride[],
): DraftOverride[] | "invalidTilt" | "invalidShare" {
    switch (editor.kind) {
        case "tilt": {
            const tilt = decimalValue(editor.text);
            return tilt !== undefined && tilt >= 0 && tilt <= 90
                ? withOverride(overrides, editor.position, { tilt })
                : "invalidTilt";
        }
        case "direction":
            return withOverride(overrides, editor.position, {
                azimuth: editor.choice.azimuth,
            });
        case "share": {
            const percent = decimalValue(editor.firstPercent);
            if (percent === undefined || !(percent > 0 && percent < 100))
                return "invalidShare";
            const first = (percent / 100).toFixed(6);
            return withOverride(
                withOverride(overrides, 1, { dc_share: first }),
                2,
                { dc_share: (1 - Number(first)).toFixed(6) },
            );
        }
    }
}

function editedCorrections(
    editor: OpenEditor,
    corrections: ReviewCorrections,
    powerUnit: PowerUnit,
    locale: string,
):
    | ReviewCorrections
    | "invalidTilt"
    | "invalidShare"
    | "positiveNumberRequired" {
    if (editor.kind === "inverter") {
        const inverterCapacityMw = powerToMw(editor.text, powerUnit, locale);
        return Number.isNaN(inverterCapacityMw)
            ? "positiveNumberRequired"
            : { ...corrections, inverterCapacityMw };
    }
    const overrides = editedOverrides(editor, corrections.overrides);
    return typeof overrides === "string"
        ? overrides
        : { ...corrections, overrides };
}

export type ReviewHandle = {
    /** The corrections with the open editor's value, or null while that value is invalid. */
    saveOpenEditor: () => ReviewCorrections | null;
};

export function ReviewSummary({
    ref,
    preview,
    answers,
    corrections,
    permittedMw,
    editor,
    setEditor,
    existing,
    locationDisplay,
    powerUnit,
    onRetryPreview,
    onEditStep,
    onChangeCorrections,
}: {
    ref: Ref<ReviewHandle>;
    preview: PreviewState;
    answers: DraftAnswers;
    corrections: ReviewCorrections;
    permittedMw: number | undefined;
    editor: ReviewEditor;
    setEditor: (editor: ReviewEditor) => void;
    existing: boolean;
    locationDisplay: { latitude: string; longitude: string };
    powerUnit: PowerUnit;
    onRetryPreview: () => void;
    onEditStep: (step: OnboardingStep, field?: string) => void;
    onChangeCorrections: (corrections: ReviewCorrections) => void;
}) {
    const { overrides, inverterCapacityMw } = corrections;
    const t = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const layout = useTranslations("PlantLayout");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const [lastEditedRow, setLastEditedRow] = useState<string | null>(null);
    const [focusRow, setFocusRow] = useState<{
        key: string;
        seq: number;
    } | null>(null);
    const directionRowRef = useRef<HTMLLIElement>(null);
    const tiltInputRef = useRef<HTMLInputElement>(null);
    const directionSelectRef = useRef<HTMLSelectElement>(null);
    const shareInputRef = useRef<HTMLInputElement>(null);
    const inverterInputRef = useRef<HTMLInputElement>(null);
    const inverterHintId = useId();
    const changeButtonRefs = useRef<Map<string, HTMLButtonElement>>(new Map());

    const setChangeRef =
        (rowKey: string) => (node: HTMLButtonElement | null) => {
            if (node) changeButtonRefs.current.set(rowKey, node);
            else changeButtonRefs.current.delete(rowKey);
        };

    const editorPosition =
        editor.kind === "tilt" || editor.kind === "direction"
            ? editor.position
            : null;
    const refusals = editor.kind === "none" ? undefined : editor.refusals;
    useEffect(() => {
        if (editor.kind === "tilt") tiltInputRef.current?.focus();
        else if (editor.kind === "direction")
            directionSelectRef.current?.focus();
        else if (editor.kind === "share") shareInputRef.current?.focus();
        else if (editor.kind === "inverter") inverterInputRef.current?.focus();
        else if (focusRow) {
            changeButtonRefs.current.get(focusRow.key)?.focus();
        }
    }, [editor.kind, editorPosition, refusals, focusRow]);

    const mountTitle = (card: DraftAnswers["mount_card"]): string =>
        card ? t(`mountCard.${card}`) : "";
    const directionTitle = (dir: DraftAnswers["direction"]): string =>
        dir ? t(`directionOption.${dir}`) : "";
    const licenceTitle = (choice: DraftAnswers["licence_choice"]): string =>
        choice ? t(`licenceCard.${choice}`) : "";
    const equipmentSummary = (equip: DraftAnswers["site_equipment"]): string =>
        !equip
            ? ""
            : equip === "none"
              ? t("equipmentNoneSummary")
              : t(`equipmentOption.${equip}`);
    const zeroExportTitle = (
        answer: DraftAnswers["zero_export_device"],
    ): string => (answer ? t(`zeroExportOption.${answer}`) : "");

    const formatPower = (mw: number, suffix: "" | " AC"): string => {
        const value = format.recorded(powerInUnit(mw, powerUnit));
        return `${value}\u00a0${powerUnit}${suffix}`;
    };

    const formatEnteredPower = (text: string, unit: string): string => {
        const parsed = decimalValue(text);
        return parsed !== undefined && !Number.isNaN(parsed)
            ? `${format.recorded(parsed)}\u00a0${unit}`
            : `${text}\u00a0${unit}`;
    };

    function closeEditor(rowKey: string) {
        setFocusRow((prev) => ({ key: rowKey, seq: (prev?.seq ?? 0) + 1 }));
        setEditor({ kind: "none" });
    }

    function saveOpenEditor(): ReviewCorrections | null {
        if (editor.kind === "none") return corrections;
        const edited = editedCorrections(
            editor,
            corrections,
            powerUnit,
            locale,
        );
        if (typeof edited === "string") {
            setEditor({
                ...editor,
                error: t(edited),
                refusals: (editor.refusals ?? 0) + 1,
            });
            return null;
        }
        const rowKey = editorRow(editor);
        onChangeCorrections(edited);
        setLastEditedRow(rowKey);
        closeEditor(rowKey);
        return edited;
    }

    useImperativeHandle(ref, () => ({
        // Sending with the assumed power open but untouched does not confirm it.
        saveOpenEditor: () =>
            editor.kind === "inverter" && !editor.edited
                ? corrections
                : saveOpenEditor(),
    }));

    function openEditor(next: OpenEditor): boolean {
        const edited = editor.kind !== "none" && editor.edited;
        if (edited && !saveOpenEditor()) return false;
        setEditor(next);
        return true;
    }

    const openInverterEditor = (mw: number | null) =>
        openEditor({
            kind: "inverter",
            text:
                mw === null
                    ? ""
                    : decimalPowerText(
                          powerInUnit(mw, powerUnit),
                          powerUnit,
                          locale,
                      ),
        });

    const openDirectionFromNotice = (array: PreviewArray) => {
        const pendingAz = pendingOverrideFor(array.position)?.azimuth;
        if (!openDirection(array.position, pendingAz ?? array.azimuth)) return;
        directionRowRef.current?.scrollIntoView({
            behavior: "smooth",
            block: "center",
        });
    };

    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    const acUnit = powerUnit === "kW" ? "kW" : "MW";
    const rowLabels = registrationRowLabels(
        t,
        config,
        layout,
        answers.licence_choice === "licensed"
            ? "licensed"
            : answers.licence_choice === "unlicensed_own_site"
              ? "unlicensed_own_site"
              : answers.licence_choice
                ? "unlicensed"
                : null,
    );
    const powerQuestionLabel = rowLabels.permitted_power;

    const shownData = preview.data;
    const technicalAssumptions = useTechnicalAssumptions(shownData?.arrays[0]);
    const directions = shownData?.directions ?? [];
    function directionAt(azimuth: number | null) {
        return (
            directions.find((option) => option.azimuth === azimuth) ??
            directions[0]
        );
    }
    function directionName(azimuth: number | null) {
        return directionTitle(directionAt(azimuth)?.direction ?? "");
    }
    function openDirection(position: number, azimuth: number | null): boolean {
        const choice = directionAt(azimuth);
        return choice
            ? openEditor({ kind: "direction", position, choice })
            : false;
    }
    const isRefreshing = preview.kind === "loading" && Boolean(shownData);
    const refreshError =
        preview.kind === "error" && Boolean(shownData) ? preview.error : null;
    const pendingOverrideFor = (position: number): DraftOverride | undefined =>
        preview.kind !== "ready"
            ? overrides.find((item) => item.position === position)
            : undefined;

    const renderInlineRefreshError = (rowKey: string) =>
        refreshError && lastEditedRow === rowKey ? (
            <div className="review-error">
                <Notice error>
                    {t("refreshFailedKeepChange", {
                        reason: displayMessage(
                            refreshError,
                            t("refreshFailed"),
                        ),
                    })}
                </Notice>
                <button
                    type="button"
                    className="button secondary"
                    onClick={onRetryPreview}
                >
                    {t("tryAgain")}
                </button>
            </div>
        ) : null;

    const renderInlineUpdating = (rowKey: string) => (
        <p
            className="fine review-row-updating"
            role="status"
            aria-atomic="true"
        >
            {isRefreshing && lastEditedRow === rowKey
                ? t("updatingReview")
                : ""}
        </p>
    );

    const renderChangeButton = (
        subject: string,
        onClick: () => void,
        rowKey?: string,
        action: "add" | "change" = "change",
    ) => (
        <button
            ref={rowKey ? setChangeRef(rowKey) : undefined}
            type="button"
            className="text-button"
            aria-label={t("actionSubject", {
                action: t(action),
                subject,
            })}
            onClick={onClick}
        >
            {t(action)}
        </button>
    );

    const renderEditable = ({
        rowKey,
        subject,
        value,
        action,
        open,
        editing,
        note,
    }: {
        rowKey: string;
        subject: string;
        value: ReactNode;
        action?: "add" | "change";
        open: () => void;
        editing: ReactNode;
        note?: ReactNode;
    }) => (
        <>
            {editing || (
                <span
                    className={
                        isRefreshing
                            ? "review-value-row review-updating"
                            : "review-value-row"
                    }
                    aria-busy={isRefreshing || undefined}
                >
                    <span>{value}</span>
                    {renderChangeButton(subject, open, rowKey, action)}
                </span>
            )}
            {note}
            {renderInlineUpdating(rowKey)}
            {renderInlineRefreshError(rowKey)}
        </>
    );

    const renderEditableRow = (
        editable: Parameters<typeof renderEditable>[0],
    ) => (
        <div key={editable.rowKey} className="review-row">
            <dt>{editable.subject}</dt>
            <dd>{renderEditable(editable)}</dd>
        </div>
    );

    const renderDirectionEditor = (
        position: number,
        subject: string,
        choice: Direction,
    ) => (
        <div className="review-inline-edit">
            <div className="field">
                <select
                    ref={directionSelectRef}
                    name="override_direction"
                    aria-label={subject}
                    value={choice.direction}
                    onChange={(event) => {
                        const selected = directions.find(
                            (option) =>
                                option.direction === event.currentTarget.value,
                        );
                        if (selected)
                            setEditor({
                                kind: "direction",
                                position,
                                choice: selected,
                                edited: true,
                            });
                    }}
                >
                    {directions.map(({ direction }) => (
                        <option key={direction} value={direction}>
                            {t(`directionOption.${direction}`)}
                        </option>
                    ))}
                </select>
            </div>
            <div className="button-group">
                <button
                    type="button"
                    className="button secondary"
                    onClick={saveOpenEditor}
                >
                    {t("save")}
                </button>
                <button
                    type="button"
                    className="text-button"
                    aria-label={t("actionSubject", {
                        action: t("cancel"),
                        subject,
                    })}
                    onClick={() => closeEditor(`direction:${position}`)}
                >
                    {t("cancel")}
                </button>
            </div>
        </div>
    );

    const answeredDirection = (): string => {
        if (
            answers.mount_card !== "roof" &&
            answers.mount_card !== "ground_fixed"
        ) {
            return "";
        }
        if (
            shownData &&
            shownData.arrays.length === 1 &&
            (answers.direction === "not_sure" ||
                answers.direction === "several_directions")
        ) {
            const single = shownData.arrays[0];
            const az = single
                ? (pendingOverrideFor(single.position)?.azimuth ??
                  (single.field_sources.azimuth !== "assumed"
                      ? single.azimuth
                      : null))
                : null;
            if (az !== null) return directionName(az);
        }
        return directionTitle(answers.direction);
    };

    const noticeText = (reason: ForecastReason) =>
        formatForecastReason(config, t, reason, {
            surface: "registration",
            canWrite: true,
            locale,
            omitDatePrefix: true,
        });
    const renderNotices = (data: PreviewOutput) => {
        const list = data.forecast_reasons.filter((r) => !r.after_approval);
        if (list.length === 0) return null;
        const undeclaredArray = data.arrays.find(
            (array) =>
                array.mount === "fixed" &&
                (array.azimuth === null ||
                    array.field_sources.azimuth === "assumed"),
        );
        return (
            <Notice>
                {list.map((item) => {
                    const reason = item.code;
                    if (reason === "undeclared_array_direction") {
                        return (
                            <p key={reason} className="review-notice-row">
                                <span>
                                    {t("setDirectionNotice", {
                                        several:
                                            answers.direction ===
                                            "several_directions"
                                                ? "yes"
                                                : "no",
                                    })}
                                </span>
                                {undeclaredArray && (
                                    <button
                                        type="button"
                                        className="text-button"
                                        onClick={() =>
                                            openDirectionFromNotice(
                                                undeclaredArray,
                                            )
                                        }
                                    >
                                        {t("setDirectionAction")}
                                    </button>
                                )}
                            </p>
                        );
                    }
                    if (reason === "missing_inverter_capacity")
                        return (
                            <p key={reason} className="review-notice-row">
                                <span>{noticeText(item)}</span>
                                {renderChangeButton(
                                    rowLabels.inverter_capacity,
                                    () => openInverterEditor(null),
                                    undefined,
                                    "add",
                                )}
                            </p>
                        );
                    const power = reason === "export_limit_not_known";
                    if (power || item.remedy === "market_code") {
                        return (
                            <p key={reason} className="review-notice-row">
                                <span>{noticeText(item)}</span>
                                {power ? (
                                    renderChangeButton(powerQuestionLabel, () =>
                                        onEditStep(
                                            "size",
                                            "permitted_power_mw",
                                        ),
                                    )
                                ) : (
                                    <button
                                        type="button"
                                        className="text-button"
                                        aria-label={t("actionSubject", {
                                            action: t("add"),
                                            subject: t("marketCodeLabel"),
                                        })}
                                        onClick={() =>
                                            onEditStep("licence", "eic")
                                        }
                                    >
                                        {t("add")}
                                    </button>
                                )}
                            </p>
                        );
                    }
                    return <p key={reason}>{noticeText(item)}</p>;
                })}
            </Notice>
        );
    };

    const isLicensed = answers.licence_choice === "licensed";
    const renderTechnicalAssumptions = (data: PreviewOutput) => {
        const lines = [
            ...(isLicensed
                ? []
                : assumedRows(data, UNLICENSED_TECHNICAL_ROWS).map(
                      ({ term, value }) => `${term}: ${value}`,
                  )),
            ...technicalAssumptions,
        ];
        if (lines.length === 0) return null;
        return (
            <details
                className={
                    isRefreshing
                        ? "review-technical-details review-updating"
                        : "review-technical-details"
                }
                aria-busy={isRefreshing || undefined}
            >
                <summary>{t("technicalAssumptions")}</summary>
                <div className="review-technical-body">
                    <ul className="review-assumptions-list">
                        {lines.map((line) => (
                            <li key={line}>{line}</li>
                        ))}
                    </ul>
                    <p className="fine">
                        <ContactText
                            text={t("trackerWriteToPyracast", {
                                contact: contactEmail,
                            })}
                        />
                    </p>
                </div>
            </details>
        );
    };

    const renderFixedAssumptions = (arrays: readonly PreviewArray[]) => {
        const isEastWest = arrays.length === 2;
        const directionWasAssumed =
            answers.direction === "not_sure" ||
            answers.direction === "several_directions";
        const sideLabel = (array: PreviewArray): string => {
            if (array.position === 1) return t("eastSide");
            return t("westSide");
        };
        return (
            <>
                {arrays.map((array) => {
                    const pendingOverride = pendingOverrideFor(array.position);
                    const displayTilt = pendingOverride?.tilt ?? array.tilt;
                    const azimuthAssumed =
                        array.field_sources.azimuth === "assumed";
                    const displayAzimuth =
                        pendingOverride?.azimuth ?? array.azimuth;
                    const showDirectionRow =
                        array.azimuth !== null &&
                        !azimuthAssumed &&
                        directionWasAssumed;
                    const editingTilt =
                        editor.kind === "tilt" &&
                        editor.position === array.position;
                    const editingDirection =
                        editor.kind === "direction" &&
                        editor.position === array.position;
                    const tiltSubject = isEastWest
                        ? `${sideLabel(array)} · ${t("tiltLabel")}`
                        : t("tiltLabel");
                    const dirSubject = isEastWest
                        ? `${sideLabel(array)} · ${t("directionLabel")}`
                        : t("directionLabel");
                    return (
                        <Fragment key={array.position}>
                            {displayTilt !== null &&
                                renderEditableRow({
                                    rowKey: `tilt:${array.position}`,
                                    subject: tiltSubject,
                                    value: `${format.recorded(displayTilt)}°`,
                                    open: () =>
                                        openEditor({
                                            kind: "tilt",
                                            position: array.position,
                                            text: String(displayTilt),
                                        }),
                                    editing: editingTilt && (
                                        <InlineNumberEditor
                                            ref={tiltInputRef}
                                            name="override_tilt"
                                            ariaLabel={tiltSubject}
                                            cancelSubject={tiltSubject}
                                            unit="°"
                                            value={editor.text}
                                            error={editor.error}
                                            onChange={(text) =>
                                                setEditor({
                                                    ...editor,
                                                    text,
                                                    edited: true,
                                                    error: undefined,
                                                })
                                            }
                                            onSave={saveOpenEditor}
                                            onCancel={() =>
                                                closeEditor(
                                                    `tilt:${array.position}`,
                                                )
                                            }
                                        />
                                    ),
                                })}
                            {showDirectionRow &&
                                renderEditableRow({
                                    rowKey: `direction:${array.position}`,
                                    subject: dirSubject,
                                    value: directionName(displayAzimuth),
                                    open: () =>
                                        openDirection(
                                            array.position,
                                            displayAzimuth,
                                        ),
                                    editing:
                                        editingDirection &&
                                        renderDirectionEditor(
                                            array.position,
                                            dirSubject,
                                            editor.choice,
                                        ),
                                })}
                        </Fragment>
                    );
                })}
                {isEastWest &&
                    arrays[0] &&
                    arrays[1] &&
                    (() => {
                        const ov1 = pendingOverrideFor(1)?.dc_share;
                        const ov2 = pendingOverrideFor(2)?.dc_share;
                        const firstShare =
                            ov1 !== undefined
                                ? Number(ov1)
                                : Number(arrays[0].dc_share);
                        const secondShare =
                            ov2 !== undefined
                                ? Number(ov2)
                                : Number(arrays[1].dc_share);
                        return renderEditableRow({
                            rowKey: "share",
                            subject: rowLabels.east_west_share,
                            value: `${format.percent(firstShare, 2)} / ${format.percent(secondShare, 2)}`,
                            open: () =>
                                openEditor({
                                    kind: "share",
                                    firstPercent: String(
                                        Math.round(firstShare * 100),
                                    ),
                                }),
                            editing: editor.kind === "share" && (
                                <InlineNumberEditor
                                    ref={shareInputRef}
                                    name="override_share"
                                    ariaLabel={t("eastSharePercentLabel")}
                                    cancelSubject={rowLabels.east_west_share}
                                    unit="%"
                                    value={editor.firstPercent}
                                    error={editor.error}
                                    onChange={(firstPercent) =>
                                        setEditor({
                                            ...editor,
                                            firstPercent,
                                            edited: true,
                                            error: undefined,
                                        })
                                    }
                                    onSave={saveOpenEditor}
                                    onCancel={() => closeEditor("share")}
                                />
                            ),
                        });
                    })()}
            </>
        );
    };

    const renderInverterCapacity = (data: PreviewOutput) => {
        const subject = rowLabels.inverter_capacity;
        const shownMw =
            preview.kind === "ready"
                ? data.inverter_capacity_mw
                : (inverterCapacityMw ?? data.assumed_inverter_capacity_mw);
        const editing = editor.kind === "inverter" ? editor : null;
        const setText = (text: string) =>
            setEditor({ kind: "inverter", text, edited: true });
        const ambiguity =
            editing && ambiguousPower(editing.text, powerUnit, locale);
        const belowPermitted =
            inverterCapacityMw !== undefined &&
            permittedMw !== undefined &&
            inverterCapacityMw < permittedMw;
        return renderEditableRow({
            rowKey: "inverter",
            subject,
            value:
                shownMw === null
                    ? layout("notKnown")
                    : formatPower(shownMw, " AC"),
            action: shownMw === null ? "add" : "change",
            open: () => openInverterEditor(shownMw),
            editing: editing && (
                <InlineNumberEditor
                    ref={inverterInputRef}
                    name="inverter_capacity"
                    ariaLabel={subject}
                    cancelSubject={subject}
                    unit={`${powerUnit} AC`}
                    value={editing.text}
                    describedBy={inverterHintId}
                    error={editing.error}
                    readings={
                        ambiguity && (
                            <ThousandsDotWarning
                                issue={ambiguity}
                                unit={powerUnit}
                                onUseWhole={setText}
                                onConfirm={(_typed, decimal) =>
                                    setText(
                                        decimalPowerText(
                                            decimal,
                                            powerUnit,
                                            locale,
                                        ),
                                    )
                                }
                            />
                        )
                    }
                    onChange={setText}
                    onSave={saveOpenEditor}
                    onCancel={() => closeEditor("inverter")}
                />
            ),
            note: (
                <>
                    <span className="field-hint" id={inverterHintId}>
                        {t("inverterCapacityHint")}
                    </span>
                    {belowPermitted && !editing && (
                        <span className="field-hint field-warning">
                            {t("inverterBelowPermitted", {
                                kind: isLicensed ? "licensed" : "unlicensed",
                            })}
                        </span>
                    )}
                </>
            ),
        });
    };

    const renderNotKnown = (data: PreviewOutput) => {
        const items = data.not_known.filter(
            (item): item is "export_limit" | "market_code" =>
                item !== "inverter_capacity" &&
                !data.forecast_reasons.some((r) =>
                    item === "export_limit"
                        ? r.code === "export_limit_not_known"
                        : r.remedy === "market_code",
                ),
        );
        const undeclared =
            answers.mount_card === "roof" ||
            answers.mount_card === "ground_fixed"
                ? data.arrays.find(
                      (a) =>
                          a.mount === "fixed" &&
                          (a.azimuth === null ||
                              a.field_sources.azimuth === "assumed"),
                  )
                : undefined;
        if (items.length === 0 && !undeclared) return null;
        const dirSubject = t("directionLabel");
        const pendingAz = undeclared
            ? pendingOverrideFor(undeclared.position)?.azimuth
            : undefined;
        return (
            <section className="review-block">
                <h3>{t("notKnownYet")}</h3>
                <ul className="review-not-known-list">
                    {undeclared && (
                        <li key="direction" ref={directionRowRef}>
                            {renderEditable({
                                rowKey: `direction:${undeclared.position}`,
                                subject: dirSubject,
                                value:
                                    pendingAz !== undefined
                                        ? directionName(pendingAz)
                                        : t(
                                              answers.direction ===
                                                  "several_directions"
                                                  ? "severalDirectionsNotKnown"
                                                  : "directionNotKnown",
                                          ),
                                open: () =>
                                    openDirection(
                                        undeclared.position,
                                        pendingAz ?? undeclared.azimuth,
                                    ),
                                editing:
                                    editor.kind === "direction" &&
                                    editor.position === undeclared.position &&
                                    renderDirectionEditor(
                                        undeclared.position,
                                        dirSubject,
                                        editor.choice,
                                    ),
                            })}
                        </li>
                    )}
                    {items.map((item) => (
                        <li key={item}>
                            {item === "market_code" ? (
                                <span className="review-value-row">
                                    <span>{t(`notKnown.${item}`)}</span>
                                    {renderChangeButton(
                                        t("marketCodeLabel"),
                                        () => onEditStep("licence", "eic"),
                                    )}
                                </span>
                            ) : (
                                t(`notKnown.${item}`)
                            )}
                        </li>
                    ))}
                </ul>
            </section>
        );
    };

    const warningLine = (warning: PreviewOutput["warnings"][number]): string =>
        t(
            warning === "dc_capacity_high"
                ? "warningDcHigh"
                : "warningPermittedAbovePanels",
            {
                kind:
                    answers.licence_choice === "licensed"
                        ? "licensed"
                        : "unlicensed",
            },
        );

    const shownDirection = answeredDirection();

    const answerValues: Partial<
        Record<
            RegistrationSummaryRowKey,
            { value: string; step?: OnboardingStep }
        >
    > = {
        location: {
            value: `${answers.name} · ${t("coordinatePair", locationDisplay)}`,
            step: existing ? undefined : "where",
        },
        mount: {
            value: [
                mountTitle(answers.mount_card),
                shownDirection,
                answers.mount_card === "other" ? answers.mount_other : "",
            ]
                .filter(Boolean)
                .join(" · "),
            step: "mount",
        },
        licence: {
            value: [
                licenceTitle(answers.licence_choice),
                answers.licence_choice === "licensed" &&
                answers.seller &&
                answers.seller !== "not_sure"
                    ? `${label("SellerKind", answers.seller)}${
                          answers.seller === "other" && answers.seller_other
                              ? ` (${answers.seller_other})`
                              : ""
                      }`
                    : "",
                answers.licence_choice === "licensed" && answers.eic
                    ? `${t("marketCodeLabel")}: ${answers.eic}`
                    : "",
            ]
                .filter(Boolean)
                .join(" · "),
            step: "licence",
        },
        dc_power: {
            value: formatEnteredPower(answers.dc_capacity_text, dcUnit),
            step: "size",
        },
        permitted_power: {
            value:
                answers.permitted_power_mode === "enter"
                    ? formatEnteredPower(answers.permitted_power_text, acUnit)
                    : t("notSure"),
            step: "size",
        },
        ...(answers.licence_choice === "unlicensed_own_site" &&
        answers.zero_export_device
            ? {
                  zero_export: {
                      value: zeroExportTitle(answers.zero_export_device),
                      step: "size" as const,
                  },
              }
            : {}),
        production_start: {
            value: answers.production_start
                ? format.longDay(answers.production_start)
                : "",
            step: "size",
        },
        equipment: {
            value: equipmentSummary(answers.site_equipment),
            step: "size",
        },
    };
    const answerRows = REGISTRATION_ANSWER_ROW_ORDER.flatMap((key) => {
        const entry = answerValues[key];
        return entry ? [{ term: rowLabels[key], ...entry }] : [];
    });

    const assumedRows = (
        data: PreviewOutput,
        keys: readonly RegistrationSummaryRowKey[],
    ): Array<{ term: string; value: string }> => {
        const values: Partial<Record<RegistrationSummaryRowKey, string>> = {
            measurement_point: config(
                measurementPointKey(data.measurement_basis),
            ),
        };
        if (data.seller_source === "assumed")
            values.seller = label("SellerKind", data.seller);
        if (data.grid_level)
            values.grid_level = label("GridLevel", data.grid_level);
        return keys.flatMap((key) => {
            const value = values[key];
            return value ? [{ term: rowLabels[key], value }] : [];
        });
    };

    const renderAssumedRow = ({
        term,
        value,
    }: ReturnType<typeof assumedRows>[number]) => (
        <div key={term} className="review-row">
            <dt>{term}</dt>
            <dd
                className={isRefreshing ? "review-updating" : undefined}
                aria-busy={isRefreshing || undefined}
            >
                {value}
            </dd>
        </div>
    );

    return (
        <div className="review-summary">
            {preview.kind === "loading" && !shownData && (
                <p role="status">{t("loadingReview")}</p>
            )}
            {preview.kind === "error" && (!shownData || !lastEditedRow) && (
                <div className="review-error">
                    <Notice error>
                        {displayMessage(preview.error, t("previewFailed"))}
                    </Notice>
                    <button
                        type="button"
                        className="button secondary"
                        onClick={onRetryPreview}
                    >
                        {t("tryAgain")}
                    </button>
                </div>
            )}

            {shownData && (
                <>
                    {renderNotices(shownData)}
                    {shownData.warnings.map((warning) => (
                        <Notice key={warning}>{warningLine(warning)}</Notice>
                    ))}
                </>
            )}

            <section className="review-block">
                <h3>{t("yourAnswers")}</h3>
                <dl className="review-grid">
                    {answerRows.map(({ term, value, step }) => (
                        <div key={term} className="review-row">
                            <dt>{term}</dt>
                            <dd>
                                <span className="review-value-row">
                                    <span>{value}</span>
                                    {step &&
                                        renderChangeButton(term, () =>
                                            onEditStep(step),
                                        )}
                                </span>
                            </dd>
                        </div>
                    ))}
                </dl>
            </section>

            {shownData && (
                <>
                    <section className="review-block">
                        <h3>{t("whatWeAssumed")}</h3>
                        <p
                            className="fine review-row-updating"
                            role="status"
                            aria-atomic="true"
                        >
                            {isRefreshing && !lastEditedRow
                                ? t("updatingReview")
                                : ""}
                        </p>
                        <dl className="review-grid">
                            {(isLicensed
                                ? REGISTRATION_ASSUMED_ROW_ORDER
                                : UNLICENSED_ASSUMED_ROWS
                            ).map((key) =>
                                key === "inverter_capacity"
                                    ? renderInverterCapacity(shownData)
                                    : assumedRows(shownData, [key]).map(
                                          renderAssumedRow,
                                      ),
                            )}
                            {(answers.mount_card === "roof" ||
                                answers.mount_card === "ground_fixed") &&
                                renderFixedAssumptions(shownData.arrays)}
                        </dl>
                        {renderTechnicalAssumptions(shownData)}
                    </section>

                    {renderNotKnown(shownData)}

                    {shownData.forecast_reasons
                        .filter((r) => r.after_approval)
                        .map((r) => (
                            <p className="fine review-footer" key={r.code}>
                                {noticeText(r)}
                            </p>
                        ))}
                    {!shownData.forecast_reasons.some((r) => r.first_day) && (
                        <p className="fine review-footer">
                            {sufficientFileRequest(
                                shownData.forecast_reasons,
                                true,
                            )
                                ? config(
                                      "forecastNotice.production_file_length",
                                  )
                                : t("reviewFooter")}
                        </p>
                    )}
                    {answers.licence_choice === "licensed" &&
                        normalizeEic(answers.eic) &&
                        answers.eic_registered_name.trim() && (
                            <Notice>
                                {t("eicConsentNotice", {
                                    code: normalizeEic(answers.eic),
                                    name: answers.eic_registered_name.trim(),
                                })}
                            </Notice>
                        )}
                </>
            )}
        </div>
    );
}
