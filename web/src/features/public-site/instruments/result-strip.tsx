"use client";

import { useEffect, useState, type ReactNode } from "react";
import styles from "./instrument.module.css";

const isAbove = (id: string) =>
    (document.getElementById(id)?.getBoundingClientRect().bottom ?? 0) < 48;

// Repeats the result once it has left the window, until the last part that
// changes it has left too.
export function ResultStrip({
    result,
    until,
    children,
}: {
    result: string;
    until: string;
    children: ReactNode;
}) {
    const [away, setAway] = useState(false);
    useEffect(() => {
        const observer = new IntersectionObserver(
            () => setAway(isAbove(result) && !isAbove(until)),
            { rootMargin: "-48px 0px 0px" },
        );
        for (const id of [result, until]) {
            const part = document.getElementById(id);
            if (part) observer.observe(part);
        }
        return () => observer.disconnect();
    }, [result, until]);
    return (
        away && (
            <div className={styles.strip} aria-hidden="true">
                <div>{children}</div>
            </div>
        )
    );
}
