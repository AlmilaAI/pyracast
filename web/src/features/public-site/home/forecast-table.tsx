"use client";

import { useState } from "react";
import type { Language } from "@/i18n/language";
import { formatDay } from "@/lib/format/time";
import { saveFile } from "@/lib/save-file";
import type { homeCopy } from "../home-copy";
import { dateLocales } from "../kgup-accuracy";
import { useExample } from "./example";
import { clockHour, mwhFormat, outageHours, outageSpan } from "./example-day";
import styles from "./home.module.css";
import { Bar, Icon } from "./icon";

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
    const [copied, setCopied] = useState<"done" | "manual" | null>(null);
    const [file, setFile] = useState<"busy" | "failed" | null>(null);
    const mwh = mwhFormat(language);
    const total = kwh.reduce((sum, value) => sum + value, 0);
    const most = Math.max(...kwh);
    const values = kwh.map(mwh).join("\n");

    async function copyHours() {
        try {
            await navigator.clipboard.writeText(values);
            setCopied("done");
        } catch {
            setCopied("manual");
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
                <b>{clockHour(kwh.indexOf(most))}</b>{" "}
                <span>({mwh(most)} MWh)</span>
            </p>
            <div className={styles.choices}>
                <button
                    type="button"
                    className={styles.outage}
                    aria-pressed={outage}
                    onClick={() => {
                        setOutage(!outage);
                        setCopied(null);
                    }}
                >
                    {copy.outage} {outageSpan}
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
                        {copied === "done"
                            ? copy.copied
                            : copied === "manual"
                              ? copy.select
                              : copy.copy}
                    </span>
                </button>
                {file === "failed" && <p role="alert">{copy.failed}</p>}
                {copied === "manual" && (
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
