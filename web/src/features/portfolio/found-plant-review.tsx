"use client";
import { useLocale, useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";
import { displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { ContactText } from "@/ui/contact-email";
import { Field } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    formatForecastReason,
    sufficientFileRequest,
} from "@/features/plant/forecast-notice";
import { ChoiceCards } from "./choice-cards";
import { CoordinateField } from "./coordinate-field";
import { decimalValue } from "./decimal";
import { normalizeEic } from "./eic";
import { MountingVisual } from "./mounting-visual";
import { otherUnitPower, powerInUnit, powerToMw } from "./onboarding-steps";
import { EicField } from "./plant-configuration-fields";
import { NumberWithUnit, PowerAnswer, PowerUnitSwitch } from "./power-answer";
import type {
    DraftAnswers,
    FoundPlantMeta,
    MountCardValue,
    PanelDirectionValue,
    PowerUnit,
    RegistrationSchemeValue,
    RegistrationSellerValue,
    ReviewCorrections,
    SiteEquipmentValue,
} from "./registration-draft";
import type { PreviewState } from "./review-summary";
import { coordinateValue } from "./site-location";
import styles from "./found-plant-review.module.css";

type PreviewOutput = components["schemas"]["RegistrationPreviewOutput"];

const MOUNT_CARDS: readonly MountCardValue[] = [
    "ground_fixed",
    "tracker",
    "roof",
    "other",
];

const DIRECTIONS: readonly PanelDirectionValue[] = [
    "south",
    "south_east",
    "south_west",
    "east",
    "west",
    "north_east",
    "north_west",
    "north",
    "east_west",
    "several_directions",
    "not_sure",
];

const LICENSED_SELLERS: readonly Exclude<
    RegistrationSellerValue,
    "not_sure"
>[] = ["self", "aggregator", "other"];

const SCHEME_OPTIONS: readonly RegistrationSchemeValue[] = [
    "yekdem",
    "yeka",
    "market",
    "other",
];

const ENDING_SCHEMES: ReadonlySet<string> = new Set([
    "yekdem",
    "yeka",
    "other",
]);

const EQUIPMENT_OPTIONS: readonly SiteEquipmentValue[] = [
    "none",
    "storage",
    "other_generation",
    "both",
];

type InlineField =
    | "name"
    | "location"
    | "mount"
    | "eic"
    | "seller"
    | "scheme"
    | "dc_capacity_mw"
    | "permitted_power_mw"
    | "production_start"
    | "site_equipment";

export function FoundPlantReview({
    answers,
    foundPlant,
    powerUnit,
    preview,
    corrections,
    fieldErrors,
    locationDisplay,
    today,
    dcHighWarning,
    permittedAboveWarning,
    dcReadings,
    permittedReadings,
    onUpdateAnswers,
    onChangeMountCard,
    onChangeDirection,
    onChangePowerUnit,
    onChangeCorrections,
    onLocationDone,
    onRetryPreview,
}: {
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
    onUpdateAnswers: (patch: Partial<DraftAnswers>, editedKey?: string) => void;
    onChangeMountCard: (next: MountCardValue) => void;
    onChangeDirection: (next: PanelDirectionValue) => void;
    onChangePowerUnit: (next: PowerUnit) => void;
    onChangeCorrections: (next: ReviewCorrections) => void;
    onLocationDone: () => void;
    onRetryPreview: () => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const layout = useTranslations("PlantLayout");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();

    const [openInline, setOpenInline] = useState<InlineField | null>(null);
    const [coordKey, setCoordKey] = useState(0);
    const [inverterEditing, setInverterEditing] = useState(false);
    const [inverterText, setInverterText] = useState("");
    const [inverterError, setInverterError] = useState("");

    const missing = new Set(foundPlant.missingKeys);
    const publicFields = new Set(foundPlant.publicFields);
    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    const acUnit = powerUnit === "kW" ? "kW" : "MW";

    const dcOther = otherUnitPower(answers.dc_capacity_text, powerUnit, locale);
    const dcEquivalent = dcOther
        ? `= ${format.recorded(dcOther.value)}\u00a0${dcOther.unit}p`
        : undefined;
    const permittedOther =
        answers.permitted_power_mode === "enter"
            ? otherUnitPower(answers.permitted_power_text, powerUnit, locale)
            : null;
    const permittedEquivalent = permittedOther
        ? `= ${format.recorded(permittedOther.value)}\u00a0${permittedOther.unit}`
        : undefined;

    const shownData: PreviewOutput | undefined =
        preview.kind === "ready"
            ? preview.data
            : preview.kind === "loading" || preview.kind === "error"
              ? preview.previous
              : undefined;

    const publicBadge = (key: string) =>
        publicFields.has(key) ? (
            <span className={styles.publicTag}>
                {`· ${t("publicRecordTag")}`}
            </span>
        ) : null;

    const formatEnteredPower = (text: string, unit: string): string => {
        const parsed = decimalValue(text);
        return parsed !== undefined && !Number.isNaN(parsed)
            ? `${format.recorded(parsed)}\u00a0${unit}`
            : text
              ? `${text}\u00a0${unit}`
              : t("notSetShort");
    };

    const schemeSummary = (): string => {
        if (!answers.scheme) return t("schemeNotKnown");
        const base = t(`schemeOption.${answers.scheme}`);
        if (ENDING_SCHEMES.has(answers.scheme) && answers.scheme_ends_on) {
            return t("schemeWithEnd", {
                scheme: base,
                date: format.longDay(answers.scheme_ends_on),
            });
        }
        return base;
    };

    const sellerSummary = (): string => {
        if (!answers.seller || answers.seller === "not_sure")
            return t("notSure");
        if (answers.seller === "other" && answers.seller_other.trim()) {
            return `${label("SellerKind", "other")} (${answers.seller_other.trim()})`;
        }
        return label("SellerKind", answers.seller);
    };

    const normalizedEic = normalizeEic(answers.eic);
    const confirmsListedCode =
        answers.licence_choice === "licensed" &&
        Boolean(normalizedEic) &&
        Boolean(answers.eic_registered_name.trim());

    const renderCoordFields = () => (
        <div
            key={coordKey}
            className="form-grid"
            onInput={(event) => {
                const target = event.target;
                if (!(target instanceof HTMLInputElement)) return;
                if (target.name === "latitude" || target.name === "longitude") {
                    onUpdateAnswers(
                        { [target.name]: target.value },
                        "location",
                    );
                }
            }}
        >
            {(["latitude", "longitude"] as const).map((axis) => {
                const raw = answers[axis];
                const parsed = raw ? coordinateValue(axis, raw) : Number.NaN;
                return (
                    <CoordinateField
                        key={axis}
                        axis={axis}
                        label={t(axis)}
                        defaultValue={Number.isNaN(parsed) ? undefined : parsed}
                    />
                );
            })}
        </div>
    );

    const renderMountControls = () => (
        <div className="onboarding-fields">
            <ChoiceCards
                name="mount_card"
                legend={t("stepHeading.mount")}
                value={answers.mount_card}
                onChange={onChangeMountCard}
                error={fieldErrors.mount_card}
                options={MOUNT_CARDS.map((card) => ({
                    value: card,
                    label: t(`mountCard.${card}`),
                    description:
                        card === "ground_fixed"
                            ? t("mountCardHelp.ground_fixed")
                            : undefined,
                }))}
            />
            {answers.mount_card === "other" && (
                <Field
                    name="mount_other"
                    label={t("mountOtherLabel")}
                    maxLength={300}
                    value={answers.mount_other}
                    onChange={(event) =>
                        onUpdateAnswers(
                            { mount_other: event.currentTarget.value },
                            "mount",
                        )
                    }
                />
            )}
            {(answers.mount_card === "roof" ||
                answers.mount_card === "ground_fixed") && (
                <ChoiceCards
                    name="direction"
                    legend={t("directionQuestion")}
                    value={answers.direction}
                    onChange={onChangeDirection}
                    error={fieldErrors.direction}
                    columns={2}
                    options={DIRECTIONS.map((dir) => ({
                        value: dir,
                        label: t(`directionOption.${dir}`),
                    }))}
                />
            )}
        </div>
    );

    const renderSellerControls = () => (
        <div className="onboarding-fields">
            <ChoiceCards
                name="seller"
                legend={t("sellerQuestion")}
                value={answers.seller}
                onChange={(seller) =>
                    onUpdateAnswers(
                        {
                            seller,
                            seller_other:
                                seller === "other" ? answers.seller_other : "",
                        },
                        "seller",
                    )
                }
                error={fieldErrors.seller}
                options={[
                    ...LICENSED_SELLERS.map((seller) => ({
                        value: seller,
                        label: label("SellerKind", seller),
                    })),
                    { value: "not_sure", label: t("notSure") },
                ]}
            />
            {answers.seller === "other" && (
                <Field
                    name="seller_other"
                    label={t("sellerOtherLabel")}
                    maxLength={200}
                    value={answers.seller_other}
                    onChange={(event) =>
                        onUpdateAnswers(
                            { seller_other: event.currentTarget.value },
                            "seller",
                        )
                    }
                />
            )}
        </div>
    );

    const renderInlineControls = (
        field: InlineField,
        body: ReactNode,
        onDone?: () => void,
    ) => (
        <div className={styles.inlinePanel}>
            {body}
            <div className="button-group">
                <button
                    type="button"
                    className="button secondary"
                    onClick={() => {
                        setOpenInline(null);
                        onDone?.();
                    }}
                >
                    {t("doneEditing")}
                </button>
            </div>
        </div>
    );

    const renderRow = ({
        field,
        term,
        value,
        action = "change",
        editor,
    }: {
        field: InlineField;
        term: string;
        value: ReactNode;
        action?: "add" | "change";
        editor: ReactNode;
    }) => {
        const isOpen = openInline === field;
        return (
            <div key={field} className="review-row">
                <dt>
                    {term}
                    {publicBadge(field)}
                </dt>
                <dd>
                    {isOpen ? (
                        editor
                    ) : (
                        <span className="review-value-row">
                            <span>{value}</span>
                            <button
                                type="button"
                                className="text-button"
                                aria-label={t("actionSubject", {
                                    action: t(action),
                                    subject: term,
                                })}
                                onClick={() => {
                                    if (field === "location")
                                        setCoordKey((k) => k + 1);
                                    setOpenInline(field);
                                }}
                            >
                                {t(action)}
                            </button>
                        </span>
                    )}
                </dd>
            </div>
        );
    };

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

    const showMountCardAtTop =
        !missing.has("mount") && !missing.has("direction");

    return (
        <div className={styles.wrapper}>
            <p className={styles.intro}>{t("foundIntro")}</p>

            {foundPlant.missingKeys.length > 0 && (
                <section className={styles.missingSection}>
                    <h3>{t("stillNeededHeading")}</h3>
                    {missing.has("location") && (
                        <div className={styles.missingItem}>
                            <p className={styles.missingReason}>
                                {t("missingReason.location")}
                            </p>
                            {renderCoordFields()}
                        </div>
                    )}
                    {missing.has("mount") && (
                        <div className={styles.missingItem}>
                            <p className={styles.missingReason}>
                                {t("missingReason.mount")}
                            </p>
                            {answers.mount_card && (
                                <MountingVisual
                                    mountCard={answers.mount_card}
                                    direction={answers.direction}
                                    mountOther={answers.mount_other}
                                />
                            )}
                            {renderMountControls()}
                        </div>
                    )}
                    {!missing.has("mount") && missing.has("direction") && (
                        <div className={styles.missingItem}>
                            <div className={styles.sectionHeader}>
                                <p className={styles.missingReason}>
                                    {t("missingReason.direction")}
                                </p>
                                {openInline !== "mount" && (
                                    <button
                                        type="button"
                                        className="text-button"
                                        onClick={() => setOpenInline("mount")}
                                    >
                                        {t("change")}
                                    </button>
                                )}
                            </div>
                            {answers.mount_card && (
                                <MountingVisual
                                    mountCard={answers.mount_card}
                                    direction={answers.direction}
                                    mountOther={answers.mount_other}
                                />
                            )}
                            {openInline === "mount" ? (
                                renderInlineControls(
                                    "mount",
                                    renderMountControls(),
                                )
                            ) : (
                                <ChoiceCards
                                    name="direction"
                                    legend={t("directionQuestion")}
                                    value={answers.direction}
                                    onChange={onChangeDirection}
                                    error={fieldErrors.direction}
                                    columns={2}
                                    options={DIRECTIONS.map((dir) => ({
                                        value: dir,
                                        label: t(`directionOption.${dir}`),
                                    }))}
                                />
                            )}
                        </div>
                    )}
                    {missing.has("dc_capacity_mw") && (
                        <div className={styles.missingItem}>
                            <p className={styles.missingReason}>
                                {t("missingReason.dc_capacity_mw")}
                            </p>
                            <PowerUnitSwitch
                                unit={powerUnit}
                                onChange={onChangePowerUnit}
                            />
                            <NumberWithUnit
                                name="dc_capacity_mw"
                                label={t("dcPowerLabel")}
                                unit={dcUnit}
                                value={answers.dc_capacity_text}
                                onChange={(dc_capacity_text) =>
                                    onUpdateAnswers(
                                        { dc_capacity_text },
                                        "dc_capacity_mw",
                                    )
                                }
                                equivalent={dcEquivalent}
                                hint={t("dcPowerHint")}
                                warning={dcHighWarning}
                                error={fieldErrors.dc_capacity_mw}
                                readings={dcReadings}
                            />
                        </div>
                    )}
                    {missing.has("permitted_power_mw") && (
                        <div className={styles.missingItem}>
                            <p className={styles.missingReason}>
                                {t("missingReason.permitted_power_mw")}
                            </p>
                            <PowerAnswer
                                legend={t("licensedPowerQuestion")}
                                unit={powerUnit}
                                mode={answers.permitted_power_mode}
                                text={answers.permitted_power_text}
                                onModeChange={(permitted_power_mode) =>
                                    onUpdateAnswers(
                                        {
                                            permitted_power_mode,
                                            permitted_power_text:
                                                permitted_power_mode === "enter"
                                                    ? answers.permitted_power_text
                                                    : "",
                                        },
                                        "permitted_power_mw",
                                    )
                                }
                                onTextChange={(permitted_power_text) =>
                                    onUpdateAnswers(
                                        { permitted_power_text },
                                        "permitted_power_mw",
                                    )
                                }
                                equivalent={permittedEquivalent}
                                warning={permittedAboveWarning}
                                error={fieldErrors.permitted_power_mw}
                                readings={permittedReadings}
                            />
                        </div>
                    )}
                    {missing.has("production_start") && (
                        <div className={styles.missingItem}>
                            <p className={styles.missingReason}>
                                {t("missingReason.production_start")}
                            </p>
                            <Field
                                type="date"
                                name="production_start"
                                label={t("productionStartLabel")}
                                hint={t("productionStartHint")}
                                max={today}
                                value={answers.production_start}
                                onChange={(event) =>
                                    onUpdateAnswers(
                                        {
                                            production_start:
                                                event.currentTarget.value,
                                        },
                                        "production_start",
                                    )
                                }
                            />
                        </div>
                    )}
                    {missing.has("seller") && (
                        <div className={styles.missingItem}>
                            <p className={styles.missingReason}>
                                {t("missingReason.seller")}
                            </p>
                            {renderSellerControls()}
                        </div>
                    )}
                </section>
            )}

            {showMountCardAtTop && answers.mount_card && (
                <section className={styles.mountSection}>
                    <div className={styles.sectionHeader}>
                        <h3>
                            {t("howPanelsStand")}
                            {publicBadge("mount")}
                        </h3>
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
                    {openInline === "mount" &&
                        renderInlineControls("mount", renderMountControls())}
                </section>
            )}

            <section className="review-block">
                <h3>{t("foundDetailsHeading")}</h3>
                <dl className="review-grid">
                    {renderRow({
                        field: "name",
                        term: config("plantName"),
                        value: answers.name || t("notSetShort"),
                        editor: renderInlineControls(
                            "name",
                            <Field
                                name="name"
                                label={config("plantName")}
                                maxLength={200}
                                value={answers.name}
                                onChange={(event) =>
                                    onUpdateAnswers(
                                        { name: event.currentTarget.value },
                                        "name",
                                    )
                                }
                            />,
                        ),
                    })}

                    {!missing.has("location") &&
                        renderRow({
                            field: "location",
                            term: t("location"),
                            value: [
                                foundPlant.province &&
                                publicFields.has("location")
                                    ? foundPlant.province
                                    : "",
                                t("coordinatePair", locationDisplay),
                            ]
                                .filter(Boolean)
                                .join(" · "),
                            editor: renderInlineControls(
                                "location",
                                renderCoordFields(),
                                onLocationDone,
                            ),
                        })}

                    {renderRow({
                        field: "eic",
                        term: t("marketCodeLabel"),
                        value: answers.eic
                            ? answers.eic_registered_name
                                ? `${normalizedEic} · ${answers.eic_registered_name}`
                                : normalizedEic
                            : t("notSetShort"),
                        editor: renderInlineControls(
                            "eic",
                            <EicField
                                initial={answers.eic}
                                label={t("marketCodeLabel")}
                                hint={t("marketCodeHint")}
                                validateInitial
                                onValueChange={(next) => {
                                    const sameListed =
                                        normalizeEic(next) ===
                                            normalizeEic(answers.eic) &&
                                        Boolean(answers.eic_registered_name);
                                    onUpdateAnswers(
                                        {
                                            eic: next,
                                            ...(sameListed
                                                ? {}
                                                : { eic_registered_name: "" }),
                                        },
                                        "eic",
                                    );
                                }}
                            />,
                        ),
                    })}

                    {!missing.has("seller") &&
                        renderRow({
                            field: "seller",
                            term: t("assumedSellerLabel"),
                            value: sellerSummary(),
                            editor: renderInlineControls(
                                "seller",
                                renderSellerControls(),
                            ),
                        })}

                    {renderRow({
                        field: "scheme",
                        term: t("schemeLabel"),
                        value: schemeSummary(),
                        action: answers.scheme ? "change" : "add",
                        editor: renderInlineControls(
                            "scheme",
                            <div className="onboarding-fields">
                                <div className="field">
                                    <label htmlFor="found-scheme-select">
                                        {t("schemeLabel")}
                                    </label>
                                    <select
                                        id="found-scheme-select"
                                        name="scheme"
                                        value={answers.scheme}
                                        onChange={(event) => {
                                            const next = event.currentTarget
                                                .value as
                                                RegistrationSchemeValue | "";
                                            onUpdateAnswers(
                                                {
                                                    scheme: next,
                                                    scheme_ends_on:
                                                        ENDING_SCHEMES.has(next)
                                                            ? answers.scheme_ends_on
                                                            : "",
                                                },
                                                "scheme",
                                            );
                                        }}
                                    >
                                        <option value="">
                                            {t("schemeNotKnown")}
                                        </option>
                                        {SCHEME_OPTIONS.map((option) => (
                                            <option key={option} value={option}>
                                                {t(`schemeOption.${option}`)}
                                            </option>
                                        ))}
                                    </select>
                                    <span className="field-hint">
                                        {t("schemeOptionalHint")}
                                    </span>
                                </div>
                                {ENDING_SCHEMES.has(answers.scheme) && (
                                    <Field
                                        type="date"
                                        name="scheme_ends_on"
                                        label={t("schemeEndsOnLabel")}
                                        hint={t("schemeEndsOnHint")}
                                        value={answers.scheme_ends_on}
                                        onChange={(event) =>
                                            onUpdateAnswers(
                                                {
                                                    scheme_ends_on:
                                                        event.currentTarget
                                                            .value,
                                                },
                                                "scheme",
                                            )
                                        }
                                    />
                                )}
                            </div>,
                        ),
                    })}

                    {!missing.has("dc_capacity_mw") &&
                        renderRow({
                            field: "dc_capacity_mw",
                            term: t("dcPowerLabel"),
                            value: formatEnteredPower(
                                answers.dc_capacity_text,
                                dcUnit,
                            ),
                            editor: renderInlineControls(
                                "dc_capacity_mw",
                                <div className="onboarding-fields">
                                    <PowerUnitSwitch
                                        unit={powerUnit}
                                        onChange={onChangePowerUnit}
                                    />
                                    <NumberWithUnit
                                        name="dc_capacity_mw"
                                        label={t("dcPowerLabel")}
                                        unit={dcUnit}
                                        value={answers.dc_capacity_text}
                                        onChange={(dc_capacity_text) =>
                                            onUpdateAnswers(
                                                { dc_capacity_text },
                                                "dc_capacity_mw",
                                            )
                                        }
                                        equivalent={dcEquivalent}
                                        hint={t("dcPowerHint")}
                                        warning={dcHighWarning}
                                        error={fieldErrors.dc_capacity_mw}
                                        readings={dcReadings}
                                    />
                                </div>,
                            ),
                        })}

                    {!missing.has("permitted_power_mw") &&
                        renderRow({
                            field: "permitted_power_mw",
                            term: t("licensedPowerQuestion"),
                            value:
                                answers.permitted_power_mode === "enter"
                                    ? formatEnteredPower(
                                          answers.permitted_power_text,
                                          acUnit,
                                      )
                                    : t("notSure"),
                            editor: renderInlineControls(
                                "permitted_power_mw",
                                <PowerAnswer
                                    legend={t("licensedPowerQuestion")}
                                    unit={powerUnit}
                                    mode={answers.permitted_power_mode}
                                    text={answers.permitted_power_text}
                                    onModeChange={(permitted_power_mode) =>
                                        onUpdateAnswers(
                                            {
                                                permitted_power_mode,
                                                permitted_power_text:
                                                    permitted_power_mode ===
                                                    "enter"
                                                        ? answers.permitted_power_text
                                                        : "",
                                            },
                                            "permitted_power_mw",
                                        )
                                    }
                                    onTextChange={(permitted_power_text) =>
                                        onUpdateAnswers(
                                            { permitted_power_text },
                                            "permitted_power_mw",
                                        )
                                    }
                                    equivalent={permittedEquivalent}
                                    warning={permittedAboveWarning}
                                    error={fieldErrors.permitted_power_mw}
                                    readings={permittedReadings}
                                />,
                            ),
                        })}

                    {!missing.has("production_start") &&
                        renderRow({
                            field: "production_start",
                            term: config("productionStart"),
                            value: answers.production_start
                                ? format.longDay(answers.production_start)
                                : t("notSetShort"),
                            editor: renderInlineControls(
                                "production_start",
                                <Field
                                    type="date"
                                    name="production_start"
                                    label={t("productionStartLabel")}
                                    hint={t("productionStartHint")}
                                    max={today}
                                    value={answers.production_start}
                                    onChange={(event) =>
                                        onUpdateAnswers(
                                            {
                                                production_start:
                                                    event.currentTarget.value,
                                            },
                                            "production_start",
                                        )
                                    }
                                />,
                            ),
                        })}

                    {renderRow({
                        field: "site_equipment",
                        term: t("equipmentLabel"),
                        value:
                            answers.site_equipment === "none"
                                ? t("equipmentNoneSummary")
                                : t(
                                      `equipmentOption.${answers.site_equipment}`,
                                  ),
                        editor: renderInlineControls(
                            "site_equipment",
                            <ChoiceCards
                                name="site_equipment"
                                legend={t("equipmentQuestion")}
                                value={answers.site_equipment}
                                onChange={(site_equipment) =>
                                    onUpdateAnswers({ site_equipment })
                                }
                                error={fieldErrors.site_equipment}
                                options={EQUIPMENT_OPTIONS.map((option) => ({
                                    value: option,
                                    label: t(`equipmentOption.${option}`),
                                }))}
                            />,
                        ),
                    })}
                </dl>
            </section>

            {preview.kind === "loading" && !shownData && (
                <p role="status">{t("loadingReview")}</p>
            )}
            {preview.kind === "error" && !shownData && (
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
                        .filter((r) => !r.after_approval)
                        .map((reason) => (
                            <Notice key={reason.code}>
                                {noticeText(reason)}
                            </Notice>
                        ))}
                    <section className="review-block">
                        <h3>{t("whatWeAssumed")}</h3>
                        <dl className="review-grid">
                            <div className="review-row">
                                <dt>{config("measurementPoint")}</dt>
                                <dd>{config("netExport")}</dd>
                            </div>
                            <div className="review-row">
                                <dt>{layout("inverterCapacity")}</dt>
                                <dd>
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
                                                        value={inverterText}
                                                        onChange={(event) => {
                                                            setInverterText(
                                                                event
                                                                    .currentTarget
                                                                    .value,
                                                            );
                                                            setInverterError(
                                                                "",
                                                            );
                                                        }}
                                                        onKeyDown={(event) => {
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
                                                    onClick={saveInverter}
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
                                        <span className="review-value-row">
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
                                                    setInverterEditing(true);
                                                }}
                                            >
                                                {shownData.inverter_capacity_mw ===
                                                null
                                                    ? t("add")
                                                    : t("change")}
                                            </button>
                                        </span>
                                    )}
                                    <span className="field-hint">
                                        {t("inverterCapacityHint")}
                                    </span>
                                </dd>
                            </div>
                        </dl>
                        {shownData.arrays[0] && (
                            <details className="review-technical-details">
                                <summary>{t("technicalAssumptions")}</summary>
                                <div className="review-technical-body">
                                    <ul className="review-assumptions-list">
                                        {shownData.arrays[0].tilt !== null && (
                                            <li>
                                                {`${t("tiltLabel")}: ${format.recorded(shownData.arrays[0].tilt)}°`}
                                            </li>
                                        )}
                                        {shownData.arrays[0].mount ===
                                            "single_axis" && (
                                            <>
                                                <li>
                                                    {t("trackerGcr", {
                                                        percent: format.percent(
                                                            shownData.arrays[0]
                                                                .gcr ?? 0.45,
                                                            2,
                                                        ),
                                                    })}
                                                </li>
                                                <li>
                                                    {shownData.arrays[0]
                                                        .axis_azimuth === 0 ||
                                                    shownData.arrays[0]
                                                        .axis_azimuth === 180
                                                        ? t(
                                                              "trackerAxisNorthSouth",
                                                          )
                                                        : t(
                                                              "trackerAxisFromNorth",
                                                              {
                                                                  deg: format.recorded(
                                                                      shownData
                                                                          .arrays[0]
                                                                          .axis_azimuth ??
                                                                          180,
                                                                  ),
                                                              },
                                                          )}
                                                </li>
                                                {shownData.arrays[0]
                                                    .max_angle !== null && (
                                                    <li>
                                                        {`${layout("rotationLimit")}: ${format.recorded(shownData.arrays[0].max_angle)}°`}
                                                    </li>
                                                )}
                                                {shownData.arrays[0]
                                                    .backtrack !== null && (
                                                    <li>
                                                        {`${layout("shadeAvoidance")}: ${layout(shownData.arrays[0].backtrack ? "on" : "off")}`}
                                                    </li>
                                                )}
                                            </>
                                        )}
                                        {shownData.arrays[0].gamma_pdc !==
                                            null && (
                                            <li>
                                                {t("heatLoss", {
                                                    value: format.percent(
                                                        Math.abs(
                                                            shownData.arrays[0]
                                                                .gamma_pdc,
                                                        ),
                                                        4,
                                                    ),
                                                })}
                                            </li>
                                        )}
                                        {shownData.arrays[0].thermal_class !==
                                            null && (
                                            <li>
                                                {`${t("airFlowLabel")}: ${t(`airFlow.${shownData.arrays[0].thermal_class}`)}`}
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
                        )}
                    </section>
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

            {confirmsListedCode && (
                <p className={styles.consent}>
                    {t("eicConsentNotice", {
                        code: normalizedEic,
                        name: answers.eic_registered_name.trim(),
                    })}
                </p>
            )}
        </div>
    );
}
