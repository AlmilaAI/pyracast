"use client";
import { useLocale, useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";
import { displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { ContactText } from "@/ui/contact-email";
import { Notice } from "@/ui/ui";
import {
    formatForecastReason,
    sufficientFileRequest,
} from "@/features/plant/forecast-notice";
import { AssumedBadge } from "./assumed-badge";
import { powerInUnit, powerToMw } from "./onboarding-steps";
import type { PowerUnit, ReviewCorrections } from "./registration-draft";
import type { PreviewState } from "./registration-state";
import {
    measurementPointKey,
    useTechnicalAssumptions,
} from "./technical-assumptions";
import styles from "./found-plant-review.module.css";

type PreviewOutput = components["schemas"]["RegistrationPreviewOutput"];

export function FoundPlantAssumptions({
    preview,
    powerUnit,
    corrections,
    extraRows,
    omitReasonCodes,
    onChangeCorrections,
    onRetryPreview,
}: {
    preview: PreviewState;
    powerUnit: PowerUnit;
    corrections: ReviewCorrections;
    extraRows?: ReactNode;
    omitReasonCodes?: ReadonlySet<string>;
    onChangeCorrections: (next: ReviewCorrections) => void;
    onRetryPreview: () => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const layout = useTranslations("PlantLayout");
    const locale = useLocale();
    const format = useFormat();

    const [inverterEditing, setInverterEditing] = useState(false);
    const [inverterText, setInverterText] = useState("");
    const [inverterError, setInverterError] = useState("");

    const shownData = preview.data;

    const noticeText = (reason: PreviewOutput["forecast_reasons"][number]) =>
        formatForecastReason(config, t, reason, {
            surface: "registration",
            canWrite: true,
            locale,
            omitDatePrefix: true,
        });

    const saveInverter = () => {
        const trimmed = inverterText.trim();
        if (!trimmed) {
            onChangeCorrections({
                ...corrections,
                inverterCapacityMw: undefined,
            });
            setInverterEditing(false);
            setInverterError("");
            return;
        }
        const mw = powerToMw(trimmed, powerUnit, locale);
        if (mw === undefined || Number.isNaN(mw)) {
            setInverterError(t("positiveNumberRequired"));
            return;
        }
        onChangeCorrections({ ...corrections, inverterCapacityMw: mw });
        setInverterEditing(false);
        setInverterError("");
    };

    const lines = useTechnicalAssumptions(shownData?.arrays[0]);
    const tilt = shownData?.arrays[0]?.tilt;
    const arrayLines =
        tilt == null
            ? lines
            : [`${t("tiltLabel")}: ${format.recorded(tilt)}°`, ...lines];

    return (
        <>
            {preview.kind === "loading" && !shownData && (
                <p role="status">{t("loadingReview")}</p>
            )}
            {preview.kind === "error" && (
                <div className="review-error">
                    <Notice error>
                        {shownData
                            ? t("refreshFailedKeepChange", {
                                  reason: displayMessage(
                                      preview.error,
                                      t("refreshFailed"),
                                  ),
                              })
                            : displayMessage(preview.error, t("previewFailed"))}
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
                    {shownData.warnings.map((warning) => (
                        <Notice key={warning}>
                            {t(
                                warning === "dc_capacity_high"
                                    ? "warningDcHigh"
                                    : "warningPermittedAbovePanels",
                                { kind: "licensed" },
                            )}
                        </Notice>
                    ))}
                    {shownData.forecast_reasons
                        .filter(
                            (r) =>
                                !r.after_approval &&
                                !omitReasonCodes?.has(r.code),
                        )
                        .map((reason) => (
                            <Notice key={reason.code}>
                                {noticeText(reason)}
                            </Notice>
                        ))}
                    <details className="review-technical-details">
                        <summary>{t("technicalAssumptions")}</summary>
                        <div className="review-technical-body">
                            <div className={styles.compactList}>
                                {extraRows}
                                <div className={styles.compactRow}>
                                    <div className={styles.rowStatic}>
                                        <span className={styles.rowTerm}>
                                            {config("measurementPoint")}
                                            <AssumedBadge
                                                label={t("assumed")}
                                            />
                                        </span>
                                        <span className={styles.rowValue}>
                                            {config(
                                                measurementPointKey(
                                                    shownData.measurement_basis,
                                                ),
                                            )}
                                        </span>
                                    </div>
                                </div>
                                <div className={styles.compactRow}>
                                    <div className={styles.rowStatic}>
                                        <span className={styles.rowTerm}>
                                            {layout("inverterCapacity")}
                                        </span>
                                        <span className={styles.rowRight}>
                                            {inverterEditing ? (
                                                <div className="review-inline-edit">
                                                    <div className="field">
                                                        <div className="input-with-unit">
                                                            <input
                                                                type="text"
                                                                inputMode="decimal"
                                                                name="inverter_capacity"
                                                                aria-label={layout(
                                                                    "inverterCapacity",
                                                                )}
                                                                value={
                                                                    inverterText
                                                                }
                                                                onChange={(
                                                                    event,
                                                                ) => {
                                                                    setInverterText(
                                                                        event
                                                                            .currentTarget
                                                                            .value,
                                                                    );
                                                                    setInverterError(
                                                                        "",
                                                                    );
                                                                }}
                                                                onKeyDown={(
                                                                    event,
                                                                ) => {
                                                                    if (
                                                                        event.key !==
                                                                        "Enter"
                                                                    )
                                                                        return;
                                                                    event.preventDefault();
                                                                    saveInverter();
                                                                }}
                                                            />
                                                            <span
                                                                className="input-unit"
                                                                aria-hidden="true"
                                                            >
                                                                {`${powerUnit} AC`}
                                                            </span>
                                                        </div>
                                                    </div>
                                                    <div className="button-group">
                                                        <button
                                                            type="button"
                                                            className="button secondary"
                                                            onClick={
                                                                saveInverter
                                                            }
                                                        >
                                                            {t("save")}
                                                        </button>
                                                        <button
                                                            type="button"
                                                            className="text-button"
                                                            onClick={() =>
                                                                setInverterEditing(
                                                                    false,
                                                                )
                                                            }
                                                        >
                                                            {t("cancel")}
                                                        </button>
                                                    </div>
                                                    {inverterError && (
                                                        <span
                                                            className="field-error"
                                                            role="alert"
                                                        >
                                                            {inverterError}
                                                        </span>
                                                    )}
                                                </div>
                                            ) : (
                                                <span
                                                    className={styles.rowRight}
                                                >
                                                    <span>
                                                        {shownData.inverter_capacity_mw ===
                                                        null
                                                            ? layout("notKnown")
                                                            : `${format.recorded(powerInUnit(shownData.inverter_capacity_mw, powerUnit))}\u00a0${powerUnit} AC`}
                                                    </span>
                                                    <button
                                                        type="button"
                                                        className="text-button"
                                                        onClick={() => {
                                                            setInverterText(
                                                                shownData.inverter_capacity_mw ===
                                                                    null
                                                                    ? ""
                                                                    : String(
                                                                          powerInUnit(
                                                                              shownData.inverter_capacity_mw,
                                                                              powerUnit,
                                                                          ),
                                                                      ),
                                                            );
                                                            setInverterEditing(
                                                                true,
                                                            );
                                                        }}
                                                    >
                                                        {shownData.inverter_capacity_mw ===
                                                        null
                                                            ? t("add")
                                                            : t("change")}
                                                    </button>
                                                </span>
                                            )}
                                        </span>
                                    </div>
                                </div>
                            </div>
                            <p className="fine">{t("inverterCapacityHint")}</p>
                            {arrayLines.length > 0 && (
                                <ul className="review-assumptions-list">
                                    {arrayLines.map((line) => (
                                        <li key={line}>{line}</li>
                                    ))}
                                </ul>
                            )}
                            <p className="fine">
                                <ContactText
                                    text={t("trackerWriteToPyracast", {
                                        contact: contactEmail,
                                    })}
                                />
                            </p>
                        </div>
                    </details>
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
                </>
            )}
        </>
    );
}
