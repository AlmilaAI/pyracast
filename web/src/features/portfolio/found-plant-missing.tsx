"use client";
import { useTranslations } from "next-intl";
import { ChoiceCards } from "./choice-cards";
import { MountingVisual } from "./mounting-visual";
import { DirectionChoiceField } from "./onboarding-step-fields";
import type { SiteEquipmentValue } from "./registration-draft";
import {
    FoundFieldControl,
    FoundInlineEditor,
    type FoundEditorHandlers,
    type InlineField,
} from "./found-plant-editors";
import styles from "./found-plant-review.module.css";

const TRAILING_MISSING_FIELDS: readonly InlineField[] = [
    "dc_capacity_mw",
    "permitted_power_mw",
    "production_start",
    "seller",
];

export function FoundMissingFields({
    missingKeys,
    openInline,
    setOpenInline,
    handlers,
}: {
    missingKeys: readonly string[];
    openInline: InlineField | null;
    setOpenInline: (next: InlineField | null) => void;
    handlers: FoundEditorHandlers;
}) {
    const t = useTranslations("PlantOnboarding");
    if (missingKeys.length === 0) return null;
    const missing = new Set(missingKeys);
    const { answers, fieldErrors, onChangeDirection } = handlers;

    return (
        <section className={styles.missingSection}>
            <h3>{t("stillNeededHeading")}</h3>
            {missing.has("location") && (
                <div className={styles.missingItem}>
                    <p className={styles.missingReason}>
                        {t("missingReason.location")}
                    </p>
                    <FoundFieldControl field="location" handlers={handlers} />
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
                    <FoundFieldControl field="mount" handlers={handlers} />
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
                        <FoundInlineEditor
                            field="mount"
                            handlers={handlers}
                            onDone={() => setOpenInline(null)}
                        />
                    ) : (
                        <DirectionChoiceField
                            value={answers.direction}
                            error={fieldErrors.direction}
                            onChange={onChangeDirection}
                        />
                    )}
                </div>
            )}
            {TRAILING_MISSING_FIELDS.filter((key) => missing.has(key)).map(
                (field) => (
                    <div key={field} className={styles.missingItem}>
                        <p className={styles.missingReason}>
                            {t(`missingReason.${field}`)}
                        </p>
                        <FoundFieldControl field={field} handlers={handlers} />
                    </div>
                ),
            )}
            {missing.has("site_equipment") && (
                <div className={styles.missingItem}>
                    <p className={styles.missingReason}>
                        {t("missingReason.site_equipment")}
                    </p>
                    <ChoiceCards
                        name="site_equipment"
                        legend={t("batteryOperatingQuestion")}
                        value={answers.site_equipment}
                        error={fieldErrors.site_equipment}
                        onChange={(site_equipment: SiteEquipmentValue) =>
                            handlers.onUpdateAnswers(
                                { site_equipment },
                                "site_equipment",
                            )
                        }
                        options={[
                            {
                                value: "storage",
                                label: t("batteryOperatingYes"),
                            },
                            {
                                value: "none",
                                label: t("batteryOperatingNo"),
                            },
                        ]}
                    />
                </div>
            )}
        </section>
    );
}
