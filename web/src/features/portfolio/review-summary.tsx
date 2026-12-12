"use client";
import { useTranslations } from "next-intl";
import { Fragment, useEffect, useRef, useState } from "react";
import { displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { ContactText } from "@/features/plant/contact-text";
import {
    resolveForecastNotice,
    type ForecastUnavailableReason,
} from "@/features/plant/forecast-notice";
import { decimalValue } from "./decimal";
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

function AssumedBadge({ label }: { label: string }) {
    return <span className="assumed-badge">{label}</span>;
}

type InlineEditor =
    | { kind: "none" }
    | { kind: "tilt"; position: number; text: string; error?: string }
    | { kind: "direction"; position: number; word: CompassWord }
    | { kind: "share"; firstPercent: string; error?: string };

export function ReviewSummary({
    preview,
    answers,
    existing,
    locationDisplay,
    powerUnit,
    onRetryPreview,
    onEditStep,
    onApplyOverride,
}: {
    preview: PreviewState;
    answers: DraftAnswers;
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
    const format = useFormat();
    const label = useLabel();
    const [editor, setEditor] = useState<InlineEditor>({ kind: "none" });
    const [lastEditedRow, setLastEditedRow] = useState<string | null>(null);
    const [focusRow, setFocusRow] = useState<{
        key: string;
        seq: number;
    } | null>(null);
    const directionRowRef = useRef<HTMLDivElement>(null);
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

    const mountTitle = (card: DraftAnswers["mount_card"]): string => {
        if (card === "roof") return t("mountCard.roof");
        if (card === "ground_fixed") return t("mountCard.ground_fixed");
        if (card === "tracker") return t("mountCard.tracker");
        if (card === "other") return t("mountCard.other");
        return "";
    };

    const directionTitle = (dir: DraftAnswers["direction"]): string => {
        if (!dir) return "";
        return t(`directionOption.${dir}`);
    };

    const licenceTitle = (choice: DraftAnswers["licence_choice"]): string => {
        if (!choice) return "";
        return t(`licenceCard.${choice}`);
    };

    const equipmentSummary = (equip: DraftAnswers["site_equipment"]): string =>
        equip === "none"
            ? t("equipmentNoneSummary")
            : t(`equipmentOption.${equip}`);

    const surplusTitle = (surplus: DraftAnswers["surplus_to_grid"]): string => {
        if (!surplus) return "";
        return t(`surplusOption.${surplus}`);
    };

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
        setEditor({
            kind: "direction",
            position: array.position,
            word: azimuthToCompassWord(array.azimuth),
        });
        directionRowRef.current?.scrollIntoView({
            behavior: "smooth",
            block: "center",
        });
    };

    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    const acUnit = powerUnit === "kW" ? "kW" : "MW";
    const powerQuestionLabel =
        answers.licence_choice === "licensed"
            ? t("licensedPowerQuestion")
            : t("unlicensedPowerQuestion");

    const shownData =
        preview.kind === "ready"
            ? preview.data
            : preview.kind === "loading" || preview.kind === "error"
              ? preview.previous
              : undefined;
    const isRefreshing = preview.kind === "loading" && Boolean(shownData);
    const refreshError =
        preview.kind === "error" && Boolean(shownData) ? preview.error : null;

    const renderInlineRefreshError = (rowKey: string) =>
        refreshError && lastEditedRow === rowKey ? (
            <div className="review-error">
                <Notice error>
                    {displayMessage(refreshError, t("previewFailed"))}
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
            if (
                single &&
                single.azimuth !== null &&
                single.field_sources.azimuth !== "assumed"
            ) {
                return t(
                    `directionOption.${azimuthToCompassWord(single.azimuth)}`,
                );
            }
        }
        return directionTitle(answers.direction);
    };

    const renderNotices = (data: PreviewOutput) => {
        const list: readonly ForecastUnavailableReason[] = data
            .forecast_unavailable_reasons?.length
            ? data.forecast_unavailable_reasons
            : data.forecast_unavailable_reason
              ? [data.forecast_unavailable_reason]
              : [];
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
                                    {answers.direction === "several_directions"
                                        ? t("setMainDirectionNotice")
                                        : t("setDirectionNotice")}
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
                        reason === "unsupported_export_limit" &&
                        data.export_limit_mw === null
                    ) {
                        return (
                            <p key={reason} className="review-notice-row">
                                <span>
                                    {t("unknownExportLimitReviewNotice")}
                                </span>
                                <button
                                    type="button"
                                    className="text-button"
                                    aria-label={t("changeSubject", {
                                        subject: powerQuestionLabel,
                                    })}
                                    onClick={() =>
                                        onEditStep("size", "permitted_power_mw")
                                    }
                                >
                                    {t("change")}
                                </button>
                            </p>
                        );
                    }
                    const resolved = resolveForecastNotice({
                        reason,
                        exportLimitMw: data.export_limit_mw,
                        mount: data.arrays[0]?.mount ?? null,
                        canWrite: true,
                        context: "registration",
                    });
                    if (!resolved) return null;
                    const message =
                        resolved.namespace === "PlantOnboarding"
                            ? t(resolved.key)
                            : config(resolved.key);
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
        const gcrPercent =
            array.gcr !== null
                ? format.recorded(Math.round(array.gcr * 100))
                : "45";
        return (
            <details className="review-technical-details">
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
                                    value: format.recorded(
                                        Number(
                                            (
                                                Math.abs(array.gamma_pdc) * 100
                                            ).toFixed(6),
                                        ),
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
                    const tiltAssumed = array.field_sources.tilt === "assumed";
                    const azimuthAssumed =
                        array.field_sources.azimuth === "assumed";
                    const showDirectionRow =
                        array.azimuth !== null &&
                        (azimuthAssumed || directionWasAssumed);
                    const editingTilt =
                        editor.kind === "tilt" &&
                        editor.position === array.position;
                    const editingDirection =
                        editor.kind === "direction" &&
                        editor.position === array.position;
                    const tiltSubject = isEastWest
                        ? t("sideTilt", { side: sideLabel(array) })
                        : t("tiltLabel");
                    const dirSubject = isEastWest
                        ? t("sideDirection", { side: sideLabel(array) })
                        : t("directionLabel");
                    return (
                        <Fragment key={array.position}>
                            {array.tilt !== null && (
                                <div className="review-row">
                                    <dt>{tiltSubject}</dt>
                                    <dd>
                                        {editingTilt ? (
                                            <div className="review-inline-edit">
                                                <div className="field">
                                                    <div className="input-with-unit">
                                                        <input
                                                            ref={tiltInputRef}
                                                            type="text"
                                                            inputMode="decimal"
                                                            name="override_tilt"
                                                            aria-label={
                                                                tiltSubject
                                                            }
                                                            value={editor.text}
                                                            onChange={(event) =>
                                                                setEditor({
                                                                    ...editor,
                                                                    text: event
                                                                        .currentTarget
                                                                        .value,
                                                                    error: undefined,
                                                                })
                                                            }
                                                        />
                                                        <span
                                                            className="input-unit"
                                                            aria-hidden="true"
                                                        >
                                                            °
                                                        </span>
                                                    </div>
                                                </div>
                                                <div className="button-group">
                                                    <button
                                                        type="button"
                                                        className="button secondary"
                                                        onClick={() =>
                                                            saveTilt(
                                                                array.position,
                                                                editor.text,
                                                            )
                                                        }
                                                    >
                                                        {t("save")}
                                                    </button>
                                                    <button
                                                        type="button"
                                                        className="text-button"
                                                        aria-label={t(
                                                            "cancelSubject",
                                                            {
                                                                subject:
                                                                    tiltSubject,
                                                            },
                                                        )}
                                                        onClick={() =>
                                                            cancelEditor(
                                                                `tilt:${array.position}`,
                                                            )
                                                        }
                                                    >
                                                        {t("cancel")}
                                                    </button>
                                                </div>
                                                {editor.error && (
                                                    <span
                                                        className="field-error"
                                                        role="alert"
                                                    >
                                                        {editor.error}
                                                    </span>
                                                )}
                                            </div>
                                        ) : (
                                            <>
                                                <span className="review-value-row">
                                                    <span>
                                                        {format.recorded(
                                                            array.tilt,
                                                        )}
                                                        °{" "}
                                                        {tiltAssumed && (
                                                            <AssumedBadge
                                                                label={t(
                                                                    "assumed",
                                                                )}
                                                            />
                                                        )}
                                                    </span>
                                                    <button
                                                        ref={setChangeRef(
                                                            `tilt:${array.position}`,
                                                        )}
                                                        type="button"
                                                        className="text-button"
                                                        aria-label={t(
                                                            "changeSubject",
                                                            {
                                                                subject:
                                                                    tiltSubject,
                                                            },
                                                        )}
                                                        onClick={() =>
                                                            setEditor({
                                                                kind: "tilt",
                                                                position:
                                                                    array.position,
                                                                text: String(
                                                                    array.tilt,
                                                                ),
                                                            })
                                                        }
                                                    >
                                                        {t("change")}
                                                    </button>
                                                </span>
                                                {renderInlineRefreshError(
                                                    `tilt:${array.position}`,
                                                )}
                                            </>
                                        )}
                                    </dd>
                                </div>
                            )}
                            {showDirectionRow && (
                                <div
                                    className="review-row"
                                    ref={
                                        array.position === 1
                                            ? directionRowRef
                                            : undefined
                                    }
                                >
                                    <dt>{dirSubject}</dt>
                                    <dd>
                                        {editingDirection ? (
                                            <div className="review-inline-edit">
                                                <div className="field">
                                                    <select
                                                        ref={directionSelectRef}
                                                        name="override_direction"
                                                        aria-label={dirSubject}
                                                        value={editor.word}
                                                        onChange={(event) =>
                                                            setEditor({
                                                                ...editor,
                                                                word: event
                                                                    .currentTarget
                                                                    .value as CompassWord,
                                                            })
                                                        }
                                                    >
                                                        {COMPASS_OPTIONS.map(
                                                            (word) => (
                                                                <option
                                                                    key={word}
                                                                    value={word}
                                                                >
                                                                    {t(
                                                                        `directionOption.${word}`,
                                                                    )}
                                                                </option>
                                                            ),
                                                        )}
                                                    </select>
                                                </div>
                                                <div className="button-group">
                                                    <button
                                                        type="button"
                                                        className="button secondary"
                                                        onClick={() =>
                                                            saveDirection(
                                                                array.position,
                                                                editor.word,
                                                            )
                                                        }
                                                    >
                                                        {t("save")}
                                                    </button>
                                                    <button
                                                        type="button"
                                                        className="text-button"
                                                        aria-label={t(
                                                            "cancelSubject",
                                                            {
                                                                subject:
                                                                    dirSubject,
                                                            },
                                                        )}
                                                        onClick={() =>
                                                            cancelEditor(
                                                                `direction:${array.position}`,
                                                            )
                                                        }
                                                    >
                                                        {t("cancel")}
                                                    </button>
                                                </div>
                                            </div>
                                        ) : (
                                            <>
                                                <span className="review-value-row">
                                                    <span>
                                                        {t(
                                                            `directionOption.${azimuthToCompassWord(array.azimuth)}`,
                                                        )}{" "}
                                                        {azimuthAssumed && (
                                                            <AssumedBadge
                                                                label={t(
                                                                    "assumed",
                                                                )}
                                                            />
                                                        )}
                                                    </span>
                                                    <button
                                                        ref={setChangeRef(
                                                            `direction:${array.position}`,
                                                        )}
                                                        type="button"
                                                        className="text-button"
                                                        aria-label={t(
                                                            "changeSubject",
                                                            {
                                                                subject:
                                                                    dirSubject,
                                                            },
                                                        )}
                                                        onClick={() =>
                                                            setEditor({
                                                                kind: "direction",
                                                                position:
                                                                    array.position,
                                                                word: azimuthToCompassWord(
                                                                    array.azimuth,
                                                                ),
                                                            })
                                                        }
                                                    >
                                                        {t("change")}
                                                    </button>
                                                </span>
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
                {isEastWest && arrays[0] && arrays[1] && (
                    <div className="review-row">
                        <dt>{t("eastWestShareLabel")}</dt>
                        <dd>
                            {editor.kind === "share" ? (
                                <div className="review-inline-edit">
                                    <div className="field">
                                        <div className="input-with-unit">
                                            <input
                                                ref={shareInputRef}
                                                type="text"
                                                inputMode="decimal"
                                                name="override_share"
                                                aria-label={t(
                                                    "eastSharePercentLabel",
                                                )}
                                                value={editor.firstPercent}
                                                onChange={(event) =>
                                                    setEditor({
                                                        ...editor,
                                                        firstPercent:
                                                            event.currentTarget
                                                                .value,
                                                        error: undefined,
                                                    })
                                                }
                                            />
                                            <span
                                                className="input-unit"
                                                aria-hidden="true"
                                            >
                                                %
                                            </span>
                                        </div>
                                    </div>
                                    <div className="button-group">
                                        <button
                                            type="button"
                                            className="button secondary"
                                            onClick={() =>
                                                saveShare(editor.firstPercent)
                                            }
                                        >
                                            {t("save")}
                                        </button>
                                        <button
                                            type="button"
                                            className="text-button"
                                            aria-label={t("cancelSubject", {
                                                subject:
                                                    t("eastWestShareLabel"),
                                            })}
                                            onClick={() =>
                                                cancelEditor("share")
                                            }
                                        >
                                            {t("cancel")}
                                        </button>
                                    </div>
                                    {editor.error && (
                                        <span
                                            className="field-error"
                                            role="alert"
                                        >
                                            {editor.error}
                                        </span>
                                    )}
                                </div>
                            ) : (
                                <>
                                    <span className="review-value-row">
                                        <span>
                                            {format.percent(
                                                Number(arrays[0].dc_share),
                                                2,
                                            )}{" "}
                                            /{" "}
                                            {format.percent(
                                                Number(arrays[1].dc_share),
                                                2,
                                            )}{" "}
                                            {arrays[0].field_sources
                                                .dc_share === "assumed" && (
                                                <AssumedBadge
                                                    label={t("assumed")}
                                                />
                                            )}
                                        </span>
                                        <button
                                            ref={setChangeRef("share")}
                                            type="button"
                                            className="text-button"
                                            aria-label={t("changeSubject", {
                                                subject:
                                                    t("eastWestShareLabel"),
                                            })}
                                            onClick={() =>
                                                setEditor({
                                                    kind: "share",
                                                    firstPercent: String(
                                                        Math.round(
                                                            Number(
                                                                arrays[0]!
                                                                    .dc_share,
                                                            ) * 100,
                                                        ),
                                                    ),
                                                })
                                            }
                                        >
                                            {t("change")}
                                        </button>
                                    </span>
                                    {renderInlineRefreshError("share")}
                                </>
                            )}
                        </dd>
                    </div>
                )}
            </>
        );
    };

    const notKnownLine = (item: PreviewOutput["not_known"][number]): string => {
        if (item === "inverter_capacity")
            return t("notKnown.inverter_capacity");
        if (item === "export_limit") return t("notKnown.export_limit");
        return t("notKnown.market_code");
    };

    const warningLine = (warning: PreviewOutput["warnings"][number]): string =>
        warning === "dc_capacity_high"
            ? t("warningDcHigh")
            : t("warningPermittedAbovePanels");

    const shownDirection = answeredDirection();

    const answerRows: Array<{
        term: string;
        value: string;
        step?: OnboardingStep;
    }> = [
        {
            term: t("location"),
            value: `${answers.name} · ${t("coordinatePair", locationDisplay)}`,
            step: existing ? undefined : "where",
        },
        {
            term: t("stepHeading.mount"),
            value: [
                mountTitle(answers.mount_card),
                shownDirection,
                answers.mount_card === "other" ? answers.mount_other : "",
            ]
                .filter(Boolean)
                .join(" · "),
            step: "mount",
        },
        {
            term: t("stepHeading.licence"),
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
        {
            term: t("dcPowerLabel"),
            value: formatEnteredPower(answers.dc_capacity_text, dcUnit),
            step: "size",
        },
        {
            term: powerQuestionLabel,
            value:
                answers.permitted_power_mode === "enter"
                    ? formatEnteredPower(answers.permitted_power_text, acUnit)
                    : t("notSure"),
            step: "size",
        },
        ...(answers.licence_choice === "unlicensed_own_site" &&
        answers.surplus_to_grid
            ? [
                  {
                      term: t("surplusQuestion"),
                      value: surplusTitle(answers.surplus_to_grid),
                      step: "size" as const,
                  },
              ]
            : []),
        {
            term: t("productionStartLabel"),
            value: answers.production_start
                ? format.longDay(answers.production_start)
                : "",
            step: "size",
        },
        {
            term: t("equipmentLabel"),
            value: equipmentSummary(answers.site_equipment),
            step: "size",
        },
    ];

    const assumedRows = (data: PreviewOutput): Array<[string, string]> => {
        const rows: Array<[string, string]> = [
            [
                config("measurementPoint"),
                config(
                    data.measurement_basis === "ac_generation"
                        ? "acGeneration"
                        : "netExport",
                ),
            ],
        ];
        if (data.seller_source === "assumed")
            rows.push([
                t("assumedSellerLabel"),
                label("SellerKind", data.seller),
            ]);
        if (data.grid_level)
            rows.push([
                t("gridLevelLabel"),
                label("GridLevel", data.grid_level),
            ]);
        if (
            data.inverter_capacity_source === "assumed" &&
            data.inverter_capacity_mw !== null
        )
            rows.push([
                layout("inverterCapacity"),
                formatPower(data.inverter_capacity_mw, " AC"),
            ]);
        if (
            data.export_limit_source === "assumed" &&
            data.export_limit_mw !== null
        )
            rows.push([
                t("exportLimitLabel"),
                formatPower(data.export_limit_mw, ""),
            ]);
        return rows;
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
                                    {step && (
                                        <button
                                            type="button"
                                            className="text-button"
                                            aria-label={t("changeSubject", {
                                                subject: term,
                                            })}
                                            onClick={() => onEditStep(step)}
                                        >
                                            {t("change")}
                                        </button>
                                    )}
                                </span>
                            </dd>
                        </div>
                    ))}
                </dl>
            </section>

            {shownData && (
                <>
                    <section
                        className={
                            isRefreshing
                                ? "review-block review-updating"
                                : "review-block"
                        }
                        aria-busy={isRefreshing || undefined}
                    >
                        <h3>{t("whatWeAssumed")}</h3>
                        {isRefreshing && (
                            <p className="fine" role="status">
                                {t("updatingReview")}
                            </p>
                        )}
                        <dl className="review-grid">
                            {assumedRows(shownData).map(([term, value]) => (
                                <div key={term} className="review-row">
                                    <dt>{term}</dt>
                                    <dd>
                                        {value}{" "}
                                        <AssumedBadge label={t("assumed")} />
                                    </dd>
                                </div>
                            ))}
                            {(answers.mount_card === "roof" ||
                                answers.mount_card === "ground_fixed") &&
                                renderFixedAssumptions(shownData.arrays)}
                        </dl>
                        {shownData.arrays[0] &&
                            renderTechnicalAssumptions(shownData.arrays[0])}
                    </section>

                    {shownData.not_known.length > 0 && (
                        <section className="review-block">
                            <h3>{t("notKnownYet")}</h3>
                            <ul className="review-not-known-list">
                                {shownData.not_known.map((item) => (
                                    <li key={item}>
                                        {item === "market_code" ? (
                                            <span className="review-value-row">
                                                <span>
                                                    {notKnownLine(item)}
                                                </span>
                                                <button
                                                    type="button"
                                                    className="text-button"
                                                    aria-label={t(
                                                        "changeSubject",
                                                        {
                                                            subject:
                                                                t(
                                                                    "marketCodeLabel",
                                                                ),
                                                        },
                                                    )}
                                                    onClick={() =>
                                                        onEditStep(
                                                            "licence",
                                                            "eic",
                                                        )
                                                    }
                                                >
                                                    {t("change")}
                                                </button>
                                            </span>
                                        ) : (
                                            notKnownLine(item)
                                        )}
                                    </li>
                                ))}
                            </ul>
                        </section>
                    )}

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
