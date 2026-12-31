"use client";

import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { createPortal, flushSync } from "react-dom";
import { plantDay } from "@/lib/format/time";
import { useClientEnabled } from "../calculator-parts";
import {
    caseFragment,
    readCaseFragment,
    type CaseFields,
} from "./case-fragment";
import styles from "./instrument.module.css";

function subscribe(listener: () => void) {
    window.addEventListener("hashchange", listener);
    return () => window.removeEventListener("hashchange", listener);
}

export function useCaseFragment(): URLSearchParams | null {
    const fragment = useSyncExternalStore(
        subscribe,
        () => location.hash,
        () => "",
    );
    return useMemo(() => readCaseFragment(fragment), [fragment]);
}

const noChanges = () => () => {};
const clockDay = () => plantDay("Europe/Istanbul");

// A page kept open or cached follows the reader's clock, not the server's.
export function useToday(servedDay: string) {
    return useSyncExternalStore(noChanges, clockDay, () => servedDay);
}

export function writeCase(fields: CaseFields) {
    const fragment = caseFragment(fields);
    if (location.hash === fragment) return;
    history.replaceState(history.state, "", fragment);
    window.dispatchEvent(new Event("hashchange"));
}

type CopyResult =
    { type: "copying" } | { type: "copied" } | { type: "failed"; text: string };

export function CaseActions({
    fields,
    title,
    summary,
}: {
    fields: CaseFields;
    title: string;
    summary: string;
}) {
    const enabled = useClientEnabled();
    const [result, setResult] = useState<CopyResult>();
    const [printing, setPrinting] = useState(false);

    useEffect(() => {
        const done = () => setPrinting(false);
        window.addEventListener("afterprint", done);
        return () => window.removeEventListener("afterprint", done);
    }, []);

    async function copy(text: string) {
        setResult({ type: "copying" });
        try {
            await navigator.clipboard.writeText(text);
            setResult({ type: "copied" });
        } catch {
            setResult({ type: "failed", text });
        }
    }

    const copying = !enabled || result?.type === "copying";
    return (
        <>
            <div className={`${styles.actions} ${styles.controls}`}>
                <button
                    type="button"
                    disabled={copying}
                    onClick={() => {
                        const url = new URL(location.href);
                        url.hash = caseFragment(fields);
                        void copy(url.href);
                    }}
                >
                    Bağlantıyı kopyala
                </button>
                <button
                    type="button"
                    disabled={copying}
                    onClick={() => void copy(summary)}
                >
                    Özeti kopyala
                </button>
                <button
                    type="button"
                    disabled={!enabled}
                    onClick={() => {
                        flushSync(() => setPrinting(true));
                        window.print();
                    }}
                >
                    Yazdır
                </button>
            </div>
            <div role="status">
                {result?.type === "copied" && "Kopyalandı."}
                {result?.type === "failed" &&
                    "Kopyalanamadı. Metni seçip kopyalayın."}
            </div>
            {result?.type === "failed" && (
                <textarea
                    className={styles.manual}
                    aria-label="Kopyalanacak metin"
                    readOnly
                    value={result.text}
                    onFocus={(event) => event.currentTarget.select()}
                />
            )}
            {printing &&
                createPortal(
                    <div className={styles.sheet} lang="tr">
                        <h1>{title}</h1>
                        <p>{summary}</p>
                    </div>,
                    document.body,
                )}
        </>
    );
}
