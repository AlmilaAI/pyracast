"use client";
import { useLocale, useTranslations } from "next-intl";
import { Fragment, useEffect, useRef, useState, type Ref } from "react";
import { displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { ContactText } from "@/features/plant/contact-text";
import {
    formatForecastNotice,
    resolveForecastNotice,
    type ForecastUnavailableReason,
} from "@/features/plant/forecast-notice";
import { AssumedBadge } from "./assumed-badge";
import { decimalValue } from "./decimal";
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
} from "./registration-draft";
import type { OnboardingStep } from "./onboarding-steps";

type PreviewOutput = components["schemas"]["RegistrationPreviewOutput"];
type PreviewArray = components["schemas"]["CapacityArrayOutput"];

export type PreviewState =
    | { kind: "idle" }
    | { kind: "loading"; previous?: PreviewOutput }
    | { kind: "error"; error: unknown; previous?: PreviewOutput }
    | { kind: "ready"; key: string; data: PreviewOutput };

type CompassWord =
    | "south"
    | "south_east"
    | "south_west"
    | "east"
    | "west"
    | "north_east"
    | "north_west"
    | "north";

const COMPASS_AZIMUTH: Record<CompassWord, number> = {
    south: 180,
    south_east: 135,
    south_west: 225,
    east: 90,
    west: 270,
    north_east: 45,
    north_west: 315,
    north: 0,
};

const COMPASS_OPTIONS: readonly CompassWord[] = [
    "south",
    "south_east",
    "south_west",
    "east",
    "west",
    "north_east",
    "north_west",
    "north",
];

function azimuthToCompassWord(azimuth: number | null): CompassWord {
    if (azimuth === null) return "south";
    const normalized = ((Math.round(azimuth) % 360) + 360) % 360;
    const match = COMPASS_OPTIONS.find(
        (word) => COMPASS_AZIMUTH[word] === normalized,
    );
    return match ?? "south";
}

function InlineNumberEditor({
    ref,
    name,
    ariaLabel,
    cancelSubject,
    unit,
    value,
    error,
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
    error?: string;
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
                        value={value}
                        onChange={(event) =>
                            onChange(event.currentTarget.value)
                        }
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
            {error && (
                <span className="field-error" role="alert">
                    {error}
                </span>
            )}
        </div>
    );
}

type InlineEditor =
    | { kind: "none" }
    | { kind: "tilt"; position: number; text: string; error?: string }
    | { kind: "direction"; position: number; word: CompassWord }
    | { kind: "share"; firstPercent: string; error?: string };

export function ReviewSummary({
    preview,
    answers,
    overrides,
    existing,
    locationDisplay,
    powerUnit,
    onRetryPreview,
    onEditStep,
    onApplyOverride,
}: {
    preview: PreviewState;
    answers: DraftAnswers;
    overrides: readonly DraftOverride[];
    existing: boolean;
    locationDisplay: { latitude: string; longitude: string };
    powerUnit: PowerUnit;
    onRetryPreview: () => void;
    onEditStep: (step: OnboardingStep, field?: string) => void;
    onApplyOverride: (
        updater: (current: DraftOverride[]) => DraftOverride[],
    ) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const layout = useTranslations("PlantLayout");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const [editor, setEditor] = useState<InlineEditor>({ kind: "none" });
    const [lastEditedRow, setLastEditedRow] = useState<string | null>(null);
    const [focusRow, setFocusRow] = useState<{
        key: string;
        seq: number;
    } | null>(null);
    const directionRowRef = useRef<HTMLLIElement>(null);
    const tiltInputRef = useRef<HTMLInputElement>(null);
    const directionSelectRef = useRef<HTMLSelectElement>(null);
    const shareInputRef = useRef<HTMLInputElement>(null);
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
    useEffect(() => {
        if (editor.kind === "tilt") tiltInputRef.current?.focus();
        else if (editor.kind === "direction")
            directionSelectRef.current?.focus();
        else if (editor.kind === "share") shareInputRef.current?.focus();
        else if (focusRow) {
            changeButtonRefs.current.get(focusRow.key)?.focus();
        }
    }, [editor.kind, editorPosition, focusRow]);

    const mountTitle = (card: DraftAnswers["mount_card"]): string =>
        card ? t(`mountCard.${card}`) : "";
    const directionTitle = (dir: DraftAnswers["direction"]): string =>
        dir ? t(`directionOption.${dir}`) : "";
    const licenceTitle = (choice: DraftAnswers["licence_choice"]): string =>
        choice ? t(`licenceCard.${choice}`) : "";
    const equipmentSummary = (equip: DraftAnswers["site_equipment"]): string =>
        equip === "none"
            ? t("equipmentNoneSummary")
            : t(`equipmentOption.${equip}`);
    const surplusTitle = (surplus: DraftAnswers["surplus_to_grid"]): string =>
        surplus ? t(`surplusOption.${surplus}`) : "";

    const formatPower = (mw: number, suffix: "" | " AC"): string => {
        if (powerUnit === "kW") {
            const kw = Number((mw * 1000).toPrecision(12));
            return `${format.recorded(kw)}\u00a0kW${suffix}`;
        }
        return `${format.recorded(mw)}\u00a0MW${suffix}`;
    };

    const formatEnteredPower = (text: string, unit: string): string => {
        const parsed = decimalValue(text);
        return parsed !== undefined && !Number.isNaN(parsed)
            ? `${format.recorded(parsed)}\u00a0${unit}`
            : `${text}\u00a0${unit}`;
    };

    function saveTilt(position: number, text: string) {
        const parsed = decimalValue(text);
        if (
            parsed === undefined ||
            Number.isNaN(parsed) ||
            parsed < 0 ||
            parsed > 90
        ) {
            setEditor({
                kind: "tilt",
                position,
                text,
                error: t("invalidTilt"),
            });
            return;
        }
        onApplyOverride((current) => {
            const existingEntry = current.find(
                (item) => item.position === position,
            );
            const updated: DraftOverride = existingEntry
                ? { ...existingEntry, tilt: parsed }
                : { position, tilt: parsed };
            return [
                ...current.filter((item) => item.position !== position),
                updated,
            ];
        });
        const rowKey = `tilt:${position}`;
        setLastEditedRow(rowKey);
        setFocusRow((prev) => ({ key: rowKey, seq: (prev?.seq ?? 0) + 1 }));
        setEditor({ kind: "none" });
    }

    function saveDirection(position: number, word: CompassWord) {
        const azimuth = COMPASS_AZIMUTH[word];
        onApplyOverride((current) => {
            const existingEntry = current.find(
                (item) => item.position === position,
            );
            const updated: DraftOverride = existingEntry
                ? { ...existingEntry, azimuth }
                : { position, azimuth };
            return [
                ...current.filter((item) => item.position !== position),
                updated,
            ];
        });
        const rowKey = `direction:${position}`;
        setLastEditedRow(rowKey);
        setFocusRow((prev) => ({ key: rowKey, seq: (prev?.seq ?? 0) + 1 }));
        setEditor({ kind: "none" });
    }

    function saveShare(firstPercentText: string) {
        const parsed = decimalValue(firstPercentText);
        if (
            parsed === undefined ||
            Number.isNaN(parsed) ||
            parsed <= 0 ||
            parsed >= 100
        ) {
            setEditor({
                kind: "share",
                firstPercent: firstPercentText,
                error: t("invalidShare"),
            });
            return;
        }
        const first = Number((parsed / 100).toFixed(6));
        const second = Number((1 - first).toFixed(6));
        onApplyOverride((current) => {
            const byPos = new Map(current.map((item) => [item.position, item]));
            const firstEntry: DraftOverride = {
                ...(byPos.get(1) ?? { position: 1 }),
                dc_share: first.toFixed(6),
            };
            const secondEntry: DraftOverride = {
                ...(byPos.get(2) ?? { position: 2 }),
                dc_share: second.toFixed(6),
            };
            return [firstEntry, secondEntry];
        });
        setLastEditedRow("share");
        setFocusRow((prev) => ({ key: "share", seq: (prev?.seq ?? 0) + 1 }));
        setEditor({ kind: "none" });
    }

    function cancelEditor(rowKey: string) {
        setFocusRow((prev) => ({ key: rowKey, seq: (prev?.seq ?? 0) + 1 }));
        setEditor({ kind: "none" });
    }

    const openDirectionFromNotice = (array: PreviewArray) => {
        const pendingAz = pendingOverrideFor(array.position)?.azimuth;
        setEditor({
            kind: "direction",
            position: array.position,
            word: azimuthToCompassWord(pendingAz ?? array.azimuth),
        });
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

    const shownData =
        preview.kind === "ready"
            ? preview.data
            : preview.kind === "loading" || preview.kind === "error"
              ? preview.previous
              : undefined;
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
    ) => (
        <button
            ref={rowKey ? setChangeRef(rowKey) : undefined}
            type="button"
            className="text-button"
            aria-label={t("actionSubject", {
                action: t("change"),
                subject,
            })}
            onClick={onClick}
        >
            {t("change")}
        </button>
    );

    const renderDirectionEditor = (
        position: number,
        subject: string,
        word: CompassWord,
    ) => (
        <div className="review-inline-edit">
            <div className="field">
                <select
                    ref={directionSelectRef}
                    name="override_direction"
                    aria-label={subject}
                    value={word}
                    onChange={(event) =>
                        setEditor({
                            kind: "direction",
                            position,
                            word: event.currentTarget.value as CompassWord,
                        })
                    }
                >
                    {COMPASS_OPTIONS.map((option) => (
                        <option key={option} value={option}>
                            {t(`directionOption.${option}`)}
                        </option>
                    ))}
                </select>
            </div>
            <div className="button-group">
                <button
                    type="button"
                    className="button secondary"
                    onClick={() => saveDirection(position, word)}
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
                    onClick={() => cancelEditor(`direction:${position}`)}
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
            if (az !== null)
                return t(`directionOption.${azimuthToCompassWord(az)}`);
        }
        return directionTitle(answers.direction);
    };

    const refusalList = (
        data: PreviewOutput,
    ): readonly ForecastUnavailableReason[] =>
        data.forecast_unavailable_reasons?.length
            ? data.forecast_unavailable_reasons
            : data.forecast_unavailable_reason
              ? [data.forecast_unavailable_reason]
              : [];

    const renderNotices = (data: PreviewOutput) => {
        const list = refusalList(data);
        if (list.length === 0) return null;
        const undeclaredArray = data.arrays.find(
            (array) =>
                array.mount === "fixed" &&
                (array.azimuth === null ||
                    array.field_sources.azimuth === "assumed"),
        );
        return (
            <Notice>
                {list.map((reason) => {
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
                    if (
                        (reason === "unsupported_export_limit" &&
                            data.export_limit_mw === null &&
                            data.measurement_basis === "net_export") ||
                        reason === "missing_inverter_capacity"
                    ) {
                        return (
                            <p key={reason} className="review-notice-row">
                                <span>
                                    {formatForecastNotice(
                                        {
                                            namespace: "PlantOnboarding",
                                            key: "unknownPowerNotice",
                                            pending: false,
                                            field:
                                                reason ===
                                                "missing_inverter_capacity"
                                                    ? "agreement"
                                                    : answers.licence_choice ===
                                                        "licensed"
                                                      ? "licensed"
                                                      : "unlicensed",
                                        },
                                        t,
                                        config,
                                        locale,
                                    )}
                                </span>
                                {renderChangeButton(powerQuestionLabel, () =>
                                    onEditStep("size", "permitted_power_mw"),
                                )}
                            </p>
                        );
                    }
                    const message = formatForecastNotice(
                        resolveForecastNotice({
                            reason,
                            exportLimitMw: data.export_limit_mw,
                            measurementBasis: data.measurement_basis,
                            mount: data.arrays[0]?.mount ?? null,
                            canWrite: true,
                            context: "registration",
                        }),
                        t,
                        config,
                        locale,
                    );
                    if (!message) return null;
                    return <p key={reason}>{message}</p>;
                })}
            </Notice>
        );
    };

    const renderTechnicalAssumptions = (array: PreviewArray) => {
        const isTracker = array.mount === "single_axis";
        if (
            !isTracker &&
            array.gamma_pdc === null &&
            array.thermal_class === null
        ) {
            return null;
        }
        const axisText =
            array.axis_azimuth === 0 || array.axis_azimuth === 180
                ? t("trackerAxisNorthSouth")
                : t("trackerAxisFromNorth", {
                      deg: format.recorded(array.axis_azimuth ?? 180),
                  });
        const gcrPercent = format.percent(array.gcr ?? 0.45, 2);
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
                        {isTracker && (
                            <>
                                <li>
                                    {t("trackerGcr", { percent: gcrPercent })}
                                </li>
                                <li>{axisText}</li>
                                {array.max_angle !== null && (
                                    <li>
                                        {layout("rotationLimit")}:{" "}
                                        {format.recorded(array.max_angle)}°
                                    </li>
                                )}
                                {array.backtrack !== null && (
                                    <li>
                                        {layout("shadeAvoidance")}:{" "}
                                        {array.backtrack
                                            ? layout("on")
                                            : layout("off")}
                                    </li>
                                )}
                            </>
                        )}
                        {array.gamma_pdc !== null && (
                            <li>
                                {t("heatLoss", {
                                    value: format.percent(
                                        Math.abs(array.gamma_pdc),
                                        4,
                                    ),
                                })}
                            </li>
                        )}
                        {array.thermal_class !== null && (
                            <li>
                                {t("airFlowLabel")}:{" "}
                                {t(`airFlow.${array.thermal_class}`)}
                            </li>
                        )}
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
            if (array.azimuth === 90 || array.position === 1)
                return t("eastSide");
            return t("westSide");
        };
        return (
            <>
                {arrays.map((array) => {
                    const pendingOverride = pendingOverrideFor(array.position);
                    const displayTilt = pendingOverride?.tilt ?? array.tilt;
                    const displayTiltAssumed =
                        pendingOverride?.tilt !== undefined
                            ? false
                            : array.field_sources.tilt === "assumed";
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
                            {displayTilt !== null && (
                                <div className="review-row">
                                    <dt>{tiltSubject}</dt>
                                    <dd>
                                        {editingTilt ? (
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
                                                        error: undefined,
                                                    })
                                                }
                                                onSave={() =>
                                                    saveTilt(
                                                        array.position,
                                                        editor.text,
                                                    )
                                                }
                                                onCancel={() =>
                                                    cancelEditor(
                                                        `tilt:${array.position}`,
                                                    )
                                                }
                                            />
                                        ) : (
                                            <>
                                                <span
                                                    className={
                                                        isRefreshing
                                                            ? "review-value-row review-updating"
                                                            : "review-value-row"
                                                    }
                                                    aria-busy={
                                                        isRefreshing ||
                                                        undefined
                                                    }
                                                >
                                                    <span>
                                                        {format.recorded(
                                                            displayTilt,
                                                        )}
                                                        °{" "}
                                                        {displayTiltAssumed && (
                                                            <AssumedBadge
                                                                label={t(
                                                                    "assumed",
                                                                )}
                                                            />
                                                        )}
                                                    </span>
                                                    {renderChangeButton(
                                                        tiltSubject,
                                                        () =>
                                                            setEditor({
                                                                kind: "tilt",
                                                                position:
                                                                    array.position,
                                                                text: String(
                                                                    displayTilt,
                                                                ),
                                                            }),
                                                        `tilt:${array.position}`,
                                                    )}
                                                </span>
                                                {renderInlineUpdating(
                                                    `tilt:${array.position}`,
                                                )}
                                                {renderInlineRefreshError(
                                                    `tilt:${array.position}`,
                                                )}
                                            </>
                                        )}
                                    </dd>
                                </div>
                            )}
                            {showDirectionRow && (
                                <div className="review-row">
                                    <dt>{dirSubject}</dt>
                                    <dd>
                                        {editingDirection ? (
                                            renderDirectionEditor(
                                                array.position,
                                                dirSubject,
                                                editor.word,
                                            )
                                        ) : (
                                            <>
                                                <span
                                                    className={
                                                        isRefreshing
                                                            ? "review-value-row review-updating"
                                                            : "review-value-row"
                                                    }
                                                    aria-busy={
                                                        isRefreshing ||
                                                        undefined
                                                    }
                                                >
                                                    <span>
                                                        {t(
                                                            `directionOption.${azimuthToCompassWord(displayAzimuth)}`,
                                                        )}
                                                    </span>
                                                    {renderChangeButton(
                                                        dirSubject,
                                                        () =>
                                                            setEditor({
                                                                kind: "direction",
                                                                position:
                                                                    array.position,
                                                                word: azimuthToCompassWord(
                                                                    displayAzimuth,
                                                                ),
                                                            }),
                                                        `direction:${array.position}`,
                                                    )}
                                                </span>
                                                {renderInlineUpdating(
                                                    `direction:${array.position}`,
                                                )}
                                                {renderInlineRefreshError(
                                                    `direction:${array.position}`,
                                                )}
                                            </>
                                        )}
                                    </dd>
                                </div>
                            )}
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
                        const shareAssumed =
                            ov1 !== undefined
                                ? false
                                : arrays[0].field_sources.dc_share ===
                                  "assumed";
                        return (
                            <div className="review-row">
                                <dt>{rowLabels.east_west_share}</dt>
                                <dd>
                                    {editor.kind === "share" ? (
                                        <InlineNumberEditor
                                            ref={shareInputRef}
                                            name="override_share"
                                            ariaLabel={t(
                                                "eastSharePercentLabel",
                                            )}
                                            cancelSubject={
                                                rowLabels.east_west_share
                                            }
                                            unit="%"
                                            value={editor.firstPercent}
                                            error={editor.error}
                                            onChange={(firstPercent) =>
                                                setEditor({
                                                    ...editor,
                                                    firstPercent,
                                                    error: undefined,
                                                })
                                            }
                                            onSave={() =>
                                                saveShare(editor.firstPercent)
                                            }
                                            onCancel={() =>
                                                cancelEditor("share")
                                            }
                                        />
                                    ) : (
                                        <>
                                            <span
                                                className={
                                                    isRefreshing
                                                        ? "review-value-row review-updating"
                                                        : "review-value-row"
                                                }
                                                aria-busy={
                                                    isRefreshing || undefined
                                                }
                                            >
                                                <span>
                                                    {format.percent(
                                                        firstShare,
                                                        2,
                                                    )}{" "}
                                                    /{" "}
                                                    {format.percent(
                                                        secondShare,
                                                        2,
                                                    )}{" "}
                                                    {shareAssumed && (
                                                        <AssumedBadge
                                                            label={t("assumed")}
                                                        />
                                                    )}
                                                </span>
                                                {renderChangeButton(
                                                    rowLabels.east_west_share,
                                                    () =>
                                                        setEditor({
                                                            kind: "share",
                                                            firstPercent:
                                                                String(
                                                                    Math.round(
                                                                        firstShare *
                                                                            100,
                                                                    ),
                                                                ),
                                                        }),
                                                    "share",
                                                )}
                                            </span>
                                            {renderInlineUpdating("share")}
                                            {renderInlineRefreshError("share")}
                                        </>
                                    )}
                                </dd>
                            </div>
                        );
                    })()}
            </>
        );
    };

    const renderNotKnown = (data: PreviewOutput) => {
        const reasons = refusalList(data);
        const unknownLimitRefused =
            data.export_limit_mw === null &&
            reasons.includes("unsupported_export_limit");
        const missingAgreementRefused =
            data.inverter_capacity_mw === null &&
            reasons.includes("missing_inverter_capacity");
        const items = data.not_known.filter(
            (item): item is "export_limit" | "market_code" =>
                item !== "inverter_capacity" &&
                !(
                    item === "export_limit" &&
                    (unknownLimitRefused || missingAgreementRefused)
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
                            {editor.kind === "direction" &&
                            editor.position === undeclared.position ? (
                                renderDirectionEditor(
                                    undeclared.position,
                                    dirSubject,
                                    editor.word,
                                )
                            ) : (
                                <>
                                    <span
                                        className={
                                            isRefreshing
                                                ? "review-value-row review-updating"
                                                : "review-value-row"
                                        }
                                        aria-busy={isRefreshing || undefined}
                                    >
                                        <span>
                                            {pendingAz !== undefined
                                                ? t(
                                                      `directionOption.${azimuthToCompassWord(pendingAz)}`,
                                                  )
                                                : t(
                                                      answers.direction ===
                                                          "several_directions"
                                                          ? "severalDirectionsNotKnown"
                                                          : "directionNotKnown",
                                                  )}
                                        </span>
                                        {renderChangeButton(
                                            dirSubject,
                                            () =>
                                                setEditor({
                                                    kind: "direction",
                                                    position:
                                                        undeclared.position,
                                                    word: azimuthToCompassWord(
                                                        pendingAz ??
                                                            undeclared.azimuth,
                                                    ),
                                                }),
                                            `direction:${undeclared.position}`,
                                        )}
                                    </span>
                                    {renderInlineUpdating(
                                        `direction:${undeclared.position}`,
                                    )}
                                    {renderInlineRefreshError(
                                        `direction:${undeclared.position}`,
                                    )}
                                </>
                            )}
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
        warning === "dc_capacity_high"
            ? t("warningDcHigh")
            : t("warningPermittedAbovePanels", {
                  kind:
                      answers.licence_choice === "licensed"
                          ? "licensed"
                          : "unlicensed",
              });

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
                answers.licence_choice === "licensed" && answers.seller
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
        answers.surplus_to_grid
            ? {
                  surplus: {
                      value: surplusTitle(answers.surplus_to_grid),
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
    ): Array<{ term: string; value: string; onChange?: () => void }> => {
        const entries: Partial<
            Record<
                RegistrationSummaryRowKey,
                { value: string; onChange?: () => void }
            >
        > = {
            measurement_point: {
                value: config(
                    data.measurement_basis === "ac_generation"
                        ? "acGeneration"
                        : "netExport",
                ),
            },
        };
        if (data.seller_source === "assumed")
            entries.seller = { value: label("SellerKind", data.seller) };
        if (data.grid_level)
            entries.grid_level = {
                value: label("GridLevel", data.grid_level),
            };
        if (
            data.inverter_capacity_source === "assumed" &&
            data.inverter_capacity_mw !== null
        )
            entries.inverter_capacity = {
                value: formatPower(data.inverter_capacity_mw, " AC"),
                onChange: () => onEditStep("size", "permitted_power_mw"),
            };
        if (
            data.export_limit_source === "assumed" &&
            data.export_limit_mw !== null
        )
            entries.export_limit = {
                value: formatPower(data.export_limit_mw, ""),
                onChange: () => onEditStep("size", "surplus_to_grid"),
            };
        return REGISTRATION_ASSUMED_ROW_ORDER.flatMap((key) => {
            const entry = entries[key];
            return entry ? [{ term: rowLabels[key], ...entry }] : [];
        });
    };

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
                            {assumedRows(shownData).map(
                                ({ term, value, onChange }) => (
                                    <div key={term} className="review-row">
                                        <dt>{term}</dt>
                                        <dd
                                            className={
                                                isRefreshing
                                                    ? "review-updating"
                                                    : undefined
                                            }
                                            aria-busy={
                                                isRefreshing || undefined
                                            }
                                        >
                                            {onChange ? (
                                                <span className="review-value-row">
                                                    <span>
                                                        {value}{" "}
                                                        <AssumedBadge
                                                            label={t("assumed")}
                                                        />
                                                    </span>
                                                    {renderChangeButton(
                                                        term,
                                                        onChange,
                                                    )}
                                                </span>
                                            ) : (
                                                <>
                                                    {value}{" "}
                                                    <AssumedBadge
                                                        label={t("assumed")}
                                                    />
                                                </>
                                            )}
                                        </dd>
                                    </div>
                                ),
                            )}
                            {(answers.mount_card === "roof" ||
                                answers.mount_card === "ground_fixed") &&
                                renderFixedAssumptions(shownData.arrays)}
                        </dl>
                        {shownData.arrays[0] &&
                            renderTechnicalAssumptions(shownData.arrays[0])}
                    </section>

                    {renderNotKnown(shownData)}

                    {shownData.forecast_unavailable_reason === null && (
                        <p className="fine review-footer">
                            {t("reviewFooter")}
                        </p>
                    )}
                </>
            )}
        </div>
    );
}
