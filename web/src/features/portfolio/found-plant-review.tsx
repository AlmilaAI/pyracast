"use client";
import { useLocale, useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";
import { useFormat } from "@/lib/format/use-format";
import { useLabel } from "@/ui/vocabulary";
import { decimalValue } from "./decimal";
import { normalizeEic } from "@/lib/eic";
import { FoundPlantAssumptions } from "./found-plant-assumptions";
import { ExchangeConsentNotice } from "./found-plant-consent";
import { mapLinkUrl } from "./found-plant-draft";
import {
    FoundInlineEditor,
    type FoundEditorHandlers,
    type InlineField,
} from "./found-plant-editors";
import { FoundMissingFields } from "./found-plant-missing";
import { FoundFactRow } from "./found-plant-row";
import { MountingVisual } from "./mounting-visual";
import { ENDING_SCHEMES } from "./onboarding-step-fields";
import { otherUnitPower } from "./onboarding-steps";
import type {
    DraftAnswers,
    FoundPlantMeta,
    MountCardValue,
    PanelDirectionValue,
    PowerUnit,
    ReviewCorrections,
} from "./registration-draft";
import type { PreviewState } from "./registration-state";
import { coordinateValue } from "./site-location";
import styles from "./found-plant-review.module.css";

type FoundPlantReviewProps = {
    answers: DraftAnswers;
    foundPlant: FoundPlantMeta;
    powerUnit: PowerUnit;
    preview: PreviewState;
    corrections: ReviewCorrections;
    fieldErrors: Readonly<Record<string, string>>;
    locationDisplay: { latitude: string; longitude: string };
    today: string;
    dcHighWarning?: string;
    permittedAboveWarning?: string;
    dcReadings?: ReactNode;
    permittedReadings?: ReactNode;
    permittedNotSureNotice?: ReactNode;
    onUpdateAnswers: (patch: Partial<DraftAnswers>, editedKey?: string) => void;
    onChangeMountCard: (next: MountCardValue) => void;
    onChangeDirection: (next: PanelDirectionValue) => void;
    onChangePowerUnit: (next: PowerUnit) => void;
    onChangeCorrections: (next: ReviewCorrections) => void;
    onLocationDone: () => void;
    onRetryPreview: () => void;
};

type RowSpec = {
    field: InlineField;
    term: string;
    value: ReactNode;
    assumed?: boolean;
    action?: "add" | "change";
    hasInteractiveValue?: boolean;
    onDone?: () => void;
};

const OMIT_EXPORT_LIMIT_REASON: ReadonlySet<string> = new Set([
    "export_limit_not_known",
]);

export function FoundPlantReview(props: FoundPlantReviewProps) {
    const {
        answers,
        foundPlant,
        powerUnit,
        preview,
        corrections,
        locationDisplay,
        permittedNotSureNotice,
        onChangeCorrections,
        onLocationDone,
        onRetryPreview,
    } = props;
    const t = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();

    const [openInline, setOpenInline] = useState<InlineField | null>(null);
    const [coordKey, setCoordKey] = useState(0);

    const missing = new Set(foundPlant.missingKeys);
    const publicFields = new Set(foundPlant.publicFields);
    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    const acUnit = powerUnit === "kW" ? "kW" : "MW";

    const dcOther = otherUnitPower(answers.dc_capacity_text, powerUnit, locale);
    const permittedOther =
        answers.permitted_power_mode === "enter"
            ? otherUnitPower(answers.permitted_power_text, powerUnit, locale)
            : null;
    const handlers: FoundEditorHandlers = {
        ...props,
        coordKey,
        dcEquivalent: dcOther
            ? `= ${format.recorded(dcOther.value)}\u00a0${dcOther.unit}p`
            : undefined,
        permittedEquivalent: permittedOther
            ? `= ${format.recorded(permittedOther.value)}\u00a0${permittedOther.unit}`
            : undefined,
    };

    const formatPower = (text: string, unit: string) => {
        const parsed = decimalValue(text);
        if (parsed !== undefined && !Number.isNaN(parsed))
            return `${format.recorded(parsed)}\u00a0${unit}`;
        return text ? `${text}\u00a0${unit}` : t("notSetShort");
    };
    const sellerSummary = () => {
        if (!answers.seller || answers.seller === "not_sure")
            return t("notSure");
        if (answers.seller === "other" && answers.seller_other.trim())
            return `${label("SellerKind", "other")} (${answers.seller_other.trim()})`;
        return label("SellerKind", answers.seller);
    };
    const schemeSummary = () => {
        if (!answers.scheme) return t("schemeNotKnown");
        const base = t(`schemeOption.${answers.scheme}`);
        return ENDING_SCHEMES.has(answers.scheme) && answers.scheme_ends_on
            ? t("schemeWithEnd", {
                  scheme: base,
                  date: format.longDay(answers.scheme_ends_on),
              })
            : base;
    };

    const latNum = coordinateValue("latitude", answers.latitude);
    const lonNum = coordinateValue("longitude", answers.longitude);
    const mapHref =
        !Number.isNaN(latNum) && !Number.isNaN(lonNum)
            ? mapLinkUrl(latNum, lonNum)
            : null;
    const showProvince =
        Boolean(foundPlant.province) && publicFields.has("location");
    const coordsText = t("coordinatePair", locationDisplay);
    const normalizedEic = normalizeEic(answers.eic);

    const renderRow = (spec: RowSpec) => (
        <FoundFactRow
            key={spec.field}
            {...spec}
            isOpen={openInline === spec.field}
            handlers={handlers}
            onOpen={() => {
                if (spec.field === "location") setCoordKey((k) => k + 1);
                setOpenInline(spec.field);
            }}
            onDone={() => {
                setOpenInline(null);
                spec.onDone?.();
            }}
        />
    );

    const locationValue = (
        <span className={styles.valueStack}>
            <span>
                {showProvince ? foundPlant.province : coordsText}
                {mapHref && (
                    <>
                        {" · "}
                        <a
                            href={mapHref}
                            target="_blank"
                            rel="noopener noreferrer"
                            className={styles.mapLink}
                        >
                            {t("seeOnMap")}
                        </a>
                    </>
                )}
            </span>
            {showProvince && (
                <span className={styles.subValue}>{coordsText}</span>
            )}
        </span>
    );

    const showMount = !missing.has("mount") && !missing.has("direction");
    const showPower =
        !missing.has("dc_capacity_mw") || !missing.has("permitted_power_mw");
    const equipmentMissing = missing.has("site_equipment");
    const equipmentInAssumptions =
        !equipmentMissing && answers.site_equipment === "none";
    const equipmentRow =
        !equipmentMissing && answers.site_equipment
            ? renderRow({
                  field: "site_equipment",
                  term: t("equipmentLabel"),
                  value: t(`equipmentOption.${answers.site_equipment}`),
                  assumed:
                      answers.site_equipment === "none" &&
                      !publicFields.has("site_equipment"),
              })
            : null;
    const showRegisteredSubname =
        Boolean(answers.eic_registered_name) &&
        answers.eic_registered_name.trim().toLocaleLowerCase(locale) !==
            answers.name.trim().toLocaleLowerCase(locale);

    return (
        <div className={styles.wrapper}>
            <p className={styles.intro}>{t("foundIntro")}</p>

            <FoundMissingFields
                missingKeys={foundPlant.missingKeys}
                openInline={openInline}
                setOpenInline={setOpenInline}
                handlers={handlers}
            />

            <section className={styles.group}>
                <div className={styles.sectionHeader}>
                    <h3>{t("foundPlaceHeading")}</h3>
                </div>
                <div className={styles.compactList}>
                    {renderRow({
                        field: "name",
                        term: config("plantName"),
                        value: answers.name || t("notSetShort"),
                    })}
                    {!missing.has("location") &&
                        renderRow({
                            field: "location",
                            term: t("location"),
                            value: locationValue,
                            hasInteractiveValue: Boolean(mapHref),
                            onDone: onLocationDone,
                        })}
                </div>
            </section>

            {showMount && answers.mount_card && (
                <section className={styles.group}>
                    <div className={styles.sectionHeader}>
                        <h3>{t("howPanelsStand")}</h3>
                        {openInline !== "mount" && (
                            <button
                                type="button"
                                className="text-button"
                                aria-label={t("actionSubject", {
                                    action: t("change"),
                                    subject: t("howPanelsStand"),
                                })}
                                onClick={() => setOpenInline("mount")}
                            >
                                {t("change")}
                            </button>
                        )}
                    </div>
                    <MountingVisual
                        mountCard={answers.mount_card}
                        direction={answers.direction}
                        mountOther={answers.mount_other}
                    />
                    {openInline === "mount" && (
                        <FoundInlineEditor
                            field="mount"
                            handlers={handlers}
                            onDone={() => setOpenInline(null)}
                        />
                    )}
                </section>
            )}

            {showPower && (
                <section className={styles.group}>
                    <div className={styles.sectionHeader}>
                        <h3>{t("foundPowerHeading")}</h3>
                    </div>
                    <div className={styles.compactList}>
                        {!missing.has("dc_capacity_mw") &&
                            renderRow({
                                field: "dc_capacity_mw",
                                term: t("dcPowerLabel"),
                                value: formatPower(
                                    answers.dc_capacity_text,
                                    dcUnit,
                                ),
                            })}
                        {!missing.has("permitted_power_mw") &&
                            renderRow({
                                field: "permitted_power_mw",
                                term: t("licensedPowerQuestion"),
                                value:
                                    answers.permitted_power_mode === "enter"
                                        ? formatPower(
                                              answers.permitted_power_text,
                                              acUnit,
                                          )
                                        : t("notSure"),
                            })}
                        {!missing.has("permitted_power_mw") &&
                            openInline !== "permitted_power_mw" &&
                            answers.permitted_power_mode === "not_sure" &&
                            permittedNotSureNotice}
                    </div>
                </section>
            )}

            <section className={styles.group}>
                <div className={styles.sectionHeader}>
                    <h3>{t("foundMarketHeading")}</h3>
                </div>
                <div className={styles.compactList}>
                    {renderRow({
                        field: "eic",
                        term: t("marketCodeLabel"),
                        value: answers.eic ? (
                            <span className={styles.valueStack}>
                                <span>{normalizedEic}</span>
                                {showRegisteredSubname && (
                                    <span className={styles.subValue}>
                                        {answers.eic_registered_name}
                                    </span>
                                )}
                            </span>
                        ) : (
                            t("notSetShort")
                        ),
                    })}
                    {!missing.has("seller") &&
                        renderRow({
                            field: "seller",
                            term: t("foundSellerLabel"),
                            value: sellerSummary(),
                            assumed: answers.seller === "not_sure",
                        })}
                    {renderRow({
                        field: "scheme",
                        term: t("schemeLabel"),
                        value: schemeSummary(),
                        action: answers.scheme ? "change" : "add",
                    })}
                    {!missing.has("production_start") &&
                        renderRow({
                            field: "production_start",
                            term: t("foundProductionStartLabel"),
                            value: answers.production_start
                                ? format.longDay(answers.production_start)
                                : t("notSetShort"),
                        })}
                    {!equipmentInAssumptions && equipmentRow}
                </div>
            </section>

            <FoundPlantAssumptions
                preview={preview}
                powerUnit={powerUnit}
                corrections={corrections}
                extraRows={equipmentInAssumptions ? equipmentRow : undefined}
                omitReasonCodes={
                    permittedNotSureNotice
                        ? OMIT_EXPORT_LIMIT_REASON
                        : undefined
                }
                onChangeCorrections={onChangeCorrections}
                onRetryPreview={onRetryPreview}
            />

            <ExchangeConsentNotice answers={answers} />
        </div>
    );
}
