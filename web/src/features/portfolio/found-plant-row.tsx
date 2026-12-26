"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { AssumedBadge } from "./assumed-badge";
import {
    FoundInlineEditor,
    type FoundEditorHandlers,
    type InlineField,
} from "./found-plant-editors";
import styles from "./found-plant-review.module.css";

export function FoundFactRow({
    field,
    term,
    value,
    assumed = false,
    action = "change",
    hasInteractiveValue = false,
    isOpen,
    handlers,
    onOpen,
    onDone,
}: {
    field: InlineField;
    term: string;
    value: ReactNode;
    assumed?: boolean;
    action?: "add" | "change";
    hasInteractiveValue?: boolean;
    isOpen: boolean;
    handlers: FoundEditorHandlers;
    onOpen: () => void;
    onDone: () => void;
}) {
    const t = useTranslations("PlantOnboarding");
    if (isOpen) {
        return (
            <div className={styles.compactRowEditing}>
                <span className={styles.rowTerm}>
                    {term}
                    {assumed && <AssumedBadge label={t("assumed")} />}
                </span>
                <FoundInlineEditor
                    field={field}
                    handlers={handlers}
                    onDone={onDone}
                />
            </div>
        );
    }

    if (hasInteractiveValue) {
        return (
            <div className={styles.compactRow}>
                <div className={styles.rowStatic}>
                    <span className={styles.rowTerm}>
                        {term}
                        {assumed && <AssumedBadge label={t("assumed")} />}
                    </span>
                    <span className={styles.rowRight}>
                        <span>{value}</span>
                        <button
                            type="button"
                            className="text-button"
                            aria-label={t("actionSubject", {
                                action: t(action),
                                subject: term,
                            })}
                            onClick={onOpen}
                        >
                            {t(action)}
                        </button>
                    </span>
                </div>
            </div>
        );
    }

    return (
        <div className={styles.compactRow}>
            <button
                type="button"
                className={styles.rowButton}
                title={t(action)}
                onClick={onOpen}
            >
                <span className={styles.rowTerm}>
                    {term}
                    {assumed && <AssumedBadge label={t("assumed")} />}
                </span>
                <span className={styles.rowValue}>
                    <span>{value}</span>
                    <span className={styles.rowCue} aria-hidden="true">
                        ›
                    </span>
                    <span className="sr-only"> — {t(action)}</span>
                </span>
            </button>
        </div>
    );
}
