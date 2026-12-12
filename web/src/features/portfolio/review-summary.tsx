"use client";
import { useLocale, useTranslations } from "next-intl";
import { Fragment, useState } from "react";
import { displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { resolveForecastNotice } from "@/features/plant/forecast-notice";
import { formatLayoutDirection } from "@/features/plant/layout-direction";
import { decimalValue } from "./capacity-value-fields";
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
    | { kind: "loading" }
    | { kind: "error"; error: unknown }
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

function ContactLine({ text }: { text: string }) {
    const parts = text.split(contactEmail);
    if (parts.length < 2) return <>{text}</>;
    return (
        <>
            {parts.map((part, index) => (
                <Fragment key={index}>
                    {index > 0 && (
                        <a href={`mailto:${contactEmail}`}>{contactEmail}</a>
                    )}
                    {part}
                </Fragment>
            ))}
        </>
    );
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
    onEditStep: (step: OnboardingStep) => void;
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

    const equipmentTitle = (equip: DraftAnswers["site_equipment"]): string =>
        t(`equipmentOption.${equip}`);

    const surplusTitle = (surplus: DraftAnswers["surplus_to_grid"]): string => {
        if (!surplus) return "";
        return t(`surplusOption.${surplus}`);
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
        setEditor({ kind: "none" });
    }

    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    const acUnit = powerUnit === "kW" ? "kW" : "MW";

    const renderNotice = (data: PreviewOutput) => {
        const resolved = resolveForecastNotice({
            reason: data.forecast_unavailable_reason,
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
        return <Notice>{message}</Notice>;
    };

    const renderTrackerAssumptions = (array: PreviewArray) => {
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
                        <li>
                            {t("trackerGcr", { percent: gcrPercent })}{" "}
                            <AssumedBadge label={t("assumed")} />
                        </li>
                        <li>
                            {axisText} <AssumedBadge label={t("assumed")} />
                        </li>
                        {array.max_angle !== null && (
                            <li>
                                {layout("rotationLimit")}:{" "}
                                {format.recorded(array.max_angle)}°{" "}
                                <AssumedBadge label={t("assumed")} />
                            </li>
                        )}
                        {array.backtrack !== null && (
                            <li>
                                {layout("shadeAvoidance")}:{" "}
                                {array.backtrack ? layout("on") : layout("off")}{" "}
                                <AssumedBadge label={t("assumed")} />
                            </li>
                        )}
                        {array.gamma_pdc !== null && (
                            <li>
                                {layout("moduleTemperatureCoefficient")}:{" "}
                                {layout("percentPerDegreeC", {
                                    value: format.recorded(
                                        Number(
                                            (array.gamma_pdc * 100).toFixed(6),
                                        ),
                                    ),
                                })}{" "}
                                <AssumedBadge label={t("assumed")} />
                            </li>
                        )}
                        {array.thermal_class !== null && (
                            <li>
                                {layout("mountingVentilation")}:{" "}
                                {layout(`ventilation.${array.thermal_class}`)}{" "}
                                <AssumedBadge label={t("assumed")} />
                            </li>
                        )}
                    </ul>
                    <p className="fine">
                        <ContactLine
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
        return (
            <>
                {arrays.map((array) => {
                    const tiltAssumed = array.field_sources.tilt === "assumed";
                    const azimuthAssumed =
                        array.field_sources.azimuth === "assumed";
                    const editingTilt =
                        editor.kind === "tilt" &&
                        editor.position === array.position;
                    const editingDirection =
                        editor.kind === "direction" &&
                        editor.position === array.position;
                    const prefix = isEastWest
                        ? `${layout("arrayNumber", { number: array.position })} · `
                        : "";
                    return (
                        <Fragment key={array.position}>
                            {array.tilt !== null && (
                                <div className="review-row">
                                    <dt>
                                        {prefix}
                                        {t("tiltLabel")}
                                    </dt>
                                    <dd>
                                        {editingTilt ? (
                                            <div className="review-inline-edit">
                                                <input
                                                    type="text"
                                                    inputMode="decimal"
                                                    name="override_tilt"
                                                    aria-label={t("tiltLabel")}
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
                                                        onClick={() =>
                                                            setEditor({
                                                                kind: "none",
                                                            })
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
                                            <span className="review-value-row">
                                                <span>
                                                    {format.recorded(
                                                        array.tilt,
                                                    )}
                                                    °{" "}
                                                    {tiltAssumed && (
                                                        <AssumedBadge
                                                            label={t("assumed")}
                                                        />
                                                    )}
                                                </span>
                                                <button
                                                    type="button"
                                                    className="text-button"
                                                    aria-label={t(
                                                        "changeSubject",
                                                        {
                                                            subject:
                                                                t("tiltLabel"),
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
                                        )}
                                    </dd>
                                </div>
                            )}
                            {array.azimuth !== null && (
                                <div className="review-row">
                                    <dt>
                                        {prefix}
                                        {t("directionLabel")}
                                    </dt>
                                    <dd>
                                        {editingDirection ? (
                                            <div className="review-inline-edit">
                                                <select
                                                    name="override_direction"
                                                    aria-label={t(
                                                        "directionLabel",
                                                    )}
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
                                                        onClick={() =>
                                                            setEditor({
                                                                kind: "none",
                                                            })
                                                        }
                                                    >
                                                        {t("cancel")}
                                                    </button>
                                                </div>
                                            </div>
                                        ) : (
                                            <span className="review-value-row">
                                                <span>
                                                    {formatLayoutDirection(
                                                        {
                                                            kind: "facing",
                                                            azimuth:
                                                                array.azimuth,
                                                        },
                                                        locale,
                                                        layout,
                                                    )}{" "}
                                                    {azimuthAssumed && (
                                                        <AssumedBadge
                                                            label={t("assumed")}
                                                        />
                                                    )}
                                                </span>
                                                <button
                                                    type="button"
                                                    className="text-button"
                                                    aria-label={t(
                                                        "changeSubject",
                                                        {
                                                            subject:
                                                                t(
                                                                    "directionLabel",
                                                                ),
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
                                    <input
                                        type="text"
                                        inputMode="decimal"
                                        name="override_share"
                                        aria-label={t("eastSharePercentLabel")}
                                        value={editor.firstPercent}
                                        onChange={(event) =>
                                            setEditor({
                                                ...editor,
                                                firstPercent:
                                                    event.currentTarget.value,
                                                error: undefined,
                                            })
                                        }
                                    />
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
                                            onClick={() =>
                                                setEditor({ kind: "none" })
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
                                        {arrays[0].field_sources.dc_share ===
                                            "assumed" && (
                                            <AssumedBadge
                                                label={t("assumed")}
                                            />
                                        )}
                                    </span>
                                    <button
                                        type="button"
                                        className="text-button"
                                        aria-label={t("changeSubject", {
                                            subject: t("eastWestShareLabel"),
                                        })}
                                        onClick={() =>
                                            setEditor({
                                                kind: "share",
                                                firstPercent: String(
                                                    Math.round(
                                                        Number(
                                                            arrays[0]!.dc_share,
                                                        ) * 100,
                                                    ),
                                                ),
                                            })
                                        }
                                    >
                                        {t("change")}
                                    </button>
                                </span>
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

    return (
        <div className="review-summary">
            {preview.kind === "loading" && (
                <p role="status">{t("loadingReview")}</p>
            )}
            {preview.kind === "error" && (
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

            {preview.kind === "ready" && (
                <>
                    {renderNotice(preview.data)}
                    {preview.data.warnings.map((warning) => (
                        <Notice key={warning}>{warningLine(warning)}</Notice>
                    ))}
                </>
            )}

            <section className="review-block">
                <h3>{t("yourAnswers")}</h3>
                <dl className="review-grid">
                    <div className="review-row">
                        <dt>{t("stepHeading.where")}</dt>
                        <dd>
                            <span className="review-value-row">
                                <span>
                                    {answers.name} · {locationDisplay.latitude}
                                    °, {locationDisplay.longitude}°
                                </span>
                                {!existing && (
                                    <button
                                        type="button"
                                        className="text-button"
                                        aria-label={t("changeSubject", {
                                            subject: t("stepHeading.where"),
                                        })}
                                        onClick={() => onEditStep("where")}
                                    >
                                        {t("change")}
                                    </button>
                                )}
                            </span>
                        </dd>
                    </div>
                    <div className="review-row">
                        <dt>{t("stepHeading.mount")}</dt>
                        <dd>
                            <span className="review-value-row">
                                <span>
                                    {mountTitle(answers.mount_card)}
                                    {answers.direction
                                        ? ` · ${directionTitle(answers.direction)}`
                                        : ""}
                                    {answers.mount_card === "other" &&
                                    answers.mount_other
                                        ? ` · ${answers.mount_other}`
                                        : ""}
                                </span>
                                <button
                                    type="button"
                                    className="text-button"
                                    aria-label={t("changeSubject", {
                                        subject: t("stepHeading.mount"),
                                    })}
                                    onClick={() => onEditStep("mount")}
                                >
                                    {t("change")}
                                </button>
                            </span>
                        </dd>
                    </div>
                    <div className="review-row">
                        <dt>{t("stepHeading.licence")}</dt>
                        <dd>
                            <span className="review-value-row">
                                <span>
                                    {licenceTitle(answers.licence_choice)}
                                    {answers.licence_choice === "licensed" &&
                                    answers.seller
                                        ? ` · ${label("SellerKind", answers.seller)}`
                                        : ""}
                                    {answers.licence_choice === "licensed" &&
                                    answers.seller === "other" &&
                                    answers.seller_other
                                        ? ` (${answers.seller_other})`
                                        : ""}
                                    {answers.licence_choice === "licensed" &&
                                    answers.eic
                                        ? ` · EIC: ${answers.eic}`
                                        : ""}
                                </span>
                                <button
                                    type="button"
                                    className="text-button"
                                    aria-label={t("changeSubject", {
                                        subject: t("stepHeading.licence"),
                                    })}
                                    onClick={() => onEditStep("licence")}
                                >
                                    {t("change")}
                                </button>
                            </span>
                        </dd>
                    </div>
                    <div className="review-row">
                        <dt>{t("stepHeading.size")}</dt>
                        <dd>
                            <span className="review-value-row">
                                <span>
                                    {answers.dc_capacity_text} {dcUnit}
                                    {" · "}
                                    {answers.permitted_power_mode === "enter"
                                        ? `${answers.permitted_power_text} ${acUnit}`
                                        : t("notSure")}
                                    {answers.licence_choice ===
                                        "unlicensed_own_site" &&
                                    answers.surplus_to_grid
                                        ? ` · ${t("surplusShort")}: ${surplusTitle(answers.surplus_to_grid)}`
                                        : ""}
                                    {" · "}
                                    {answers.production_start}
                                    {" · "}
                                    {equipmentTitle(answers.site_equipment)}
                                </span>
                                <button
                                    type="button"
                                    className="text-button"
                                    aria-label={t("changeSubject", {
                                        subject: t("stepHeading.size"),
                                    })}
                                    onClick={() => onEditStep("size")}
                                >
                                    {t("change")}
                                </button>
                            </span>
                        </dd>
                    </div>
                </dl>
            </section>

            {preview.kind === "ready" && (
                <>
                    <section className="review-block">
                        <h3>{t("whatWeAssumed")}</h3>
                        <dl className="review-grid">
                            <div className="review-row">
                                <dt>{config("measurementPoint")}</dt>
                                <dd>
                                    {preview.data.measurement_basis ===
                                    "ac_generation"
                                        ? config("acGeneration")
                                        : config("netExport")}{" "}
                                    <AssumedBadge label={t("assumed")} />
                                </dd>
                            </div>
                            {preview.data.seller_source === "assumed" && (
                                <div className="review-row">
                                    <dt>{t("assumedSellerLabel")}</dt>
                                    <dd>
                                        {label(
                                            "SellerKind",
                                            preview.data.seller,
                                        )}{" "}
                                        <AssumedBadge label={t("assumed")} />
                                    </dd>
                                </div>
                            )}
                            {preview.data.grid_level && (
                                <div className="review-row">
                                    <dt>{t("gridLevelLabel")}</dt>
                                    <dd>
                                        {label(
                                            "GridLevel",
                                            preview.data.grid_level,
                                        )}{" "}
                                        <AssumedBadge label={t("assumed")} />
                                    </dd>
                                </div>
                            )}
                            {preview.data.inverter_capacity_source ===
                                "assumed" &&
                                preview.data.inverter_capacity_mw !== null && (
                                    <div className="review-row">
                                        <dt>{layout("inverterCapacity")}</dt>
                                        <dd>
                                            {format.recorded(
                                                preview.data
                                                    .inverter_capacity_mw,
                                            )}
                                            {"\u00a0MW AC"}{" "}
                                            <AssumedBadge
                                                label={t("assumed")}
                                            />
                                        </dd>
                                    </div>
                                )}
                            {preview.data.export_limit_source === "assumed" &&
                                preview.data.export_limit_mw !== null && (
                                    <div className="review-row">
                                        <dt>{config("exportLimitLabel")}</dt>
                                        <dd>
                                            {format.recorded(
                                                preview.data.export_limit_mw,
                                            )}
                                            {"\u00a0MW"}{" "}
                                            <AssumedBadge
                                                label={t("assumed")}
                                            />
                                        </dd>
                                    </div>
                                )}
                            {(answers.mount_card === "roof" ||
                                answers.mount_card === "ground_fixed") &&
                                renderFixedAssumptions(preview.data.arrays)}
                        </dl>
                        {answers.mount_card === "tracker" &&
                            preview.data.arrays[0] &&
                            renderTrackerAssumptions(preview.data.arrays[0])}
                    </section>

                    {preview.data.not_known.length > 0 && (
                        <section className="review-block">
                            <h3>{t("notKnownYet")}</h3>
                            <ul className="review-not-known-list">
                                {preview.data.not_known.map((item) => (
                                    <li key={item}>{notKnownLine(item)}</li>
                                ))}
                            </ul>
                        </section>
                    )}
                </>
            )}

            <p className="fine review-footer">{t("reviewFooter")}</p>
        </div>
    );
}
