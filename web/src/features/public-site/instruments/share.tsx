"use client";

import type { MouseEvent } from "react";
import { CaseActions } from "./case-actions";
import { caseFragment, type CaseFields } from "./case-fragment";
import styles from "./instrument.module.css";

// A phone opens its own share sheet; elsewhere the three ways to take the
// case along unfold in place.
export function Share(props: {
    fields: CaseFields;
    title: string;
    summary: string;
}) {
    function share(event: MouseEvent) {
        if (!("share" in navigator) || !matchMedia("(pointer: coarse)").matches)
            return;
        event.preventDefault();
        const url = new URL(location.href);
        url.hash = caseFragment(props.fields);
        // Closing the sheet rejects; there is nothing to tell the reader.
        navigator
            .share({ title: props.title, text: props.summary, url: url.href })
            .catch(() => {});
    }
    return (
        <details className={styles.fold}>
            <summary onClick={share}>Paylaş</summary>
            <CaseActions {...props} />
        </details>
    );
}
