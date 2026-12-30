"use client";

import { useState } from "react";
import { contactEmail } from "@/lib/public-metadata";
import styles from "./legal-page.module.css";

type CopyState = "idle" | "copied" | "failed";

export function ContactCopyButton({
    label,
    copiedText,
    failedText,
    manualLabel,
}: {
    label: string;
    copiedText: string;
    failedText: string;
    manualLabel: string;
}) {
    const [state, setState] = useState<CopyState>("idle");

    async function handleCopy() {
        try {
            if (!navigator.clipboard?.writeText) {
                throw new Error("clipboard unavailable");
            }
            await navigator.clipboard.writeText(contactEmail);
            setState("copied");
        } catch {
            setState("failed");
        }
    }

    return (
        <span className={styles.copyEmailWrap}>
            <button
                type="button"
                className={styles.copyEmailButton}
                onClick={() => void handleCopy()}
            >
                {label}
            </button>
            <span
                className={styles.copyStatus}
                role="status"
                data-copy-state={state}
            >
                {state === "copied"
                    ? copiedText
                    : state === "failed"
                      ? failedText
                      : ""}
            </span>
            {state === "failed" && (
                <input
                    type="text"
                    readOnly
                    className={styles.copyManual}
                    aria-label={manualLabel}
                    value={contactEmail}
                    onFocus={(event) => event.currentTarget.select()}
                />
            )}
        </span>
    );
}
