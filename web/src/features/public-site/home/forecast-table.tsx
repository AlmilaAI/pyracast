"use client";

import { useEffect, useState } from "react";
import type { Language } from "@/i18n/language";
import { formatDay } from "@/lib/format/time";
import { saveFile } from "@/lib/save-file";
import { dateLocales } from "../date-locales";
import type { homeCopy } from "../home-copy";
import { useExample } from "./example";
import { clockHour, mwhFormat, outageHours, outageSpan } from "./example-day";
import styles from "./home.module.css";
import { Bar, Icon } from "./icon";

const copiedMs = 3000;
const selectAll = (column: HTMLTextAreaElement | null) => column?.select();

type HomeCopy = (typeof homeCopy)["tr"]["home"];

/** Tomorrow's 24 hours of the example, to copy or to take away in Excel. */
export function ForecastTable({
    language,
    copy,
    sheet,
}: {
    language: Language;
    copy: HomeCopy["table"];
    sheet: HomeCopy["sheet"];
}) {
    const { now, kwh, daylight, outage, setOutage } = useExample();
    const [taken, setTaken] = useState<{
        values: string;
        by: "button" | "hand";
    } | null>(null);
    const [file, setFile] = useState<"busy" | "failed" | null>(null);
    const mwh = mwhFormat(language);
    const total = kwh.reduce((sum, value) => sum + value, 0);
    const most = Math.max(...kwh);
    const atPeak = kwh.filter((value) => value === most).length;
    const values = kwh.map(mwh).join("\n");
    // Other hours than those copied take the message back.
    const copied = taken?.values === values ? taken.by : null;
    useEffect(() => {
        if (taken?.by !== "button") return;
        const timer = setTimeout(() => setTaken(null), copiedMs);
        return () => clearTimeout(timer);
    }, [taken]);

    async function copyHours() {
        try {
            await navigator.clipboard.writeText(values);
            setTaken({ values, by: "button" });
        } catch {
            setTaken({ values, by: "hand" });
        }
    }
    async function download() {
        setFile("busy");
        try {
            const [{ workbookBlob }, { exampleSheet }] = await Promise.all([
                import("@/lib/workbook"),
                import("./sheet"),
            ]);
            const span = outage ? outageSpan : null;
            saveFile(
                await workbookBlob(
                    exampleSheet(sheet, now.day, kwh, daylight, span),
                ),
                `Pyracast-${now.day}-${language}.xlsx`,
            );
            setFile(null);
        } catch {
            setFile("failed");
        }
    }
    const half = (from: number) => (
        <table className={styles.half}>
            <thead>
                <tr>
                    <th scope="col">{copy.hour}</th>
                    <td />
                    <th scope="col">MWh</th>
                </tr>
            </thead>
            <tbody>
                {kwh.slice(from, from + 12).map((value, index) => {
                    const hour = from + index;
                    return (
                        <tr
                            key={hour}
                            data-dark={daylight[hour] ? undefined : ""}
                            data-out={
                                outage && outageHours.includes(hour)
                                    ? ""
                                    : undefined
                            }
                        >
                            <th scope="row">{clockHour(hour)}</th>
                            <td>
                                <Bar value={value} of={most} />
                            </td>
                            <td>{mwh(value)}</td>
                        </tr>
                    );
                })}
            </tbody>
        </table>
    );
    return (
        <div className={styles.work}>
            <h3>
                {copy.plant}{" "}
                <span>
                    ·{" "}
                    <time dateTime={now.day}>
                        {formatDay(dateLocales[language], now.day, "long")}
                    </time>
                </span>
            </h3>
            <p className={styles.tableBasis}>{copy.basis}</p>
            <p className={styles.result} aria-live="polite">
                {copy.total} <b>{mwh(total)} MWh</b> · {copy.peak}{" "}
                {atPeak === 1 ? (
                    <>
                        <b>{clockHour(kwh.indexOf(most))}</b>{" "}
                        <span>({mwh(most)} MWh)</span>
                    </>
                ) : (
                    <b>{mwh(most)} MWh</b>
                )}
            </p>
            <div className={styles.choices}>
                <button
                    type="button"
                    className={styles.outage}
                    aria-pressed={outage}
                    onClick={() => setOutage(!outage)}
                >
                    {`${copy.outage} ${outageSpan}`}
                </button>
                <label className={styles.allHours}>
                    <input type="checkbox" /> {copy.allHours}
                </label>
            </div>
            <div className={styles.hours}>
                {half(0)}
                {half(12)}
            </div>
            <div className={styles.downloads}>
                <button
                    type="button"
                    className={styles.button}
                    disabled={file === "busy"}
                    onClick={() => void download()}
                >
                    <Icon name="download" /> {copy.download}
                </button>
                <button
                    type="button"
                    className={styles.copy}
                    onClick={() => void copyHours()}
                >
                    <Icon name="copy" />
                    <span aria-live="polite">
                        {copied === "button"
                            ? copy.copied
                            : copied === "hand"
                              ? copy.select
                              : copy.copy}
                    </span>
                </button>
                {file === "failed" && <p role="alert">{copy.failed}</p>}
                {copied === "hand" && (
                    <textarea
                        ref={selectAll}
                        readOnly
                        aria-label="MWh"
                        value={values}
                    />
                )}
            </div>
        </div>
    );
}
