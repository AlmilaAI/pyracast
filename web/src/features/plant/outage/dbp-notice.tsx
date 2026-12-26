"use client";

import { useTranslations } from "next-intl";
import { useState } from "react";
import { useFormat } from "@/lib/format/use-format";
import styles from "./dbp-notice.module.css";
import type { OutageRow } from "./model";

// Live DBP address is not published as of 26/12/2026; swap url, labelKey and noteKey here
// together once the production portal opens (1 January 2027).
const DBP_LINK = {
    url: "https://www.epias.com.tr/tum-duyurular/piyasa-duyurulari/elektrik/gop/dahili-bilgi-platformu-simulasyon-ortami-hk/",
    labelKey: "openAnnouncement" as const,
    noteKey: "announcementNote" as const,
};

const ISTANBUL = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Istanbul",
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
});
const FAULT_KINDS = new Set(["inverter", "panels", "multiple"]);

const fmtIst = (ms: number, dateOnly: boolean) => {
    const s = ISTANBUL.format(new Date(ms)).replace(",", "");
    return dateOnly ? s.slice(0, 10) : s;
};

export function DbpNoticeNote({ outage }: { outage: OutageRow }) {
    const t = useTranslations("DbpNotice");
    const { recorded } = useFormat();
    const [copied, setCopied] = useState<"idle" | "copied" | "failed">("idle");
    const notice = outage.dbp_notice;
    if (!notice) return null;

    const missing = t("enterOnDbp");
    const mwCell = (mw: number | null) =>
        mw === null ? missing : t("mwValue", { mw: recorded(mw) });
    const isAgg = notice.filer === "aggregator";
    const lossMw =
        notice.certainty === "required" ? notice.unavailable_mw : null;
    const lead =
        lossMw !== null
            ? t(isAgg ? "requiredAggregator" : "requiredPlant", {
                  mw: recorded(lossMw),
              })
            : t(isAgg ? "possibleAggregator" : "possiblePlant");

    const partial =
        outage.effect === "stations_out" ||
        outage.effect === "reduced_capacity";
    const planned =
        outage.planned ||
        Date.parse(outage.starts_at) > Date.parse(outage.created_at);
    const faultKind =
        outage.kind === "maintenance"
            ? "maintenance"
            : FAULT_KINDS.has(outage.kind)
              ? "fault"
              : "other";
    const startMs = Date.parse(outage.starts_at);
    const fmtBound = (ms: number) =>
        partial
            ? t("enterHourOnDbp", { date: fmtIst(ms, true) })
            : fmtIst(ms, false);
    const endValue = outage.ends_at
        ? fmtBound(Date.parse(outage.ends_at) - (partial ? 1 : 0))
        : outage.expected_return_on
          ? t("enterReturnHourOnDbp", {
                date: outage.expected_return_on.split("-").reverse().join("/"),
            })
          : t("enterEndHourOnDbp");
    const desc = [outage.title.trim(), outage.notes.trim()]
        .filter(Boolean)
        .join(" — ");
    const rows = [
        ["facility", notice.facility],
        ["eic", notice.eic ?? missing],
        ["uevcb", notice.uevcb ?? missing],
        ["plannedUnplanned", t(planned ? "planned" : "unplanned")],
        ["faultMaintenance", t(faultKind)],
        ["eventStatus", t("active")],
        ["startDate", fmtBound(startMs)],
        ["endDate", endValue],
        ["availableCapacity", mwCell(notice.available_mw)],
        ["unavailableCapacity", mwCell(notice.unavailable_mw)],
        ["description", desc || missing],
    ] as const;

    const handleCopy = () => {
        const text = rows
            .map(([k, v]) => `${t(`fields.${k}`)}: ${v}`)
            .join("\n");
        navigator.clipboard.writeText(text).then(
            () => setCopied("copied"),
            () => setCopied("failed"),
        );
    };

    return (
        <aside className={styles.note} data-dbp-notice="card">
            <p className={styles.lead}>{lead}</p>
            <details
                className={styles.details}
                onToggle={() => setCopied("idle")}
            >
                <summary className={styles.summary}>
                    {t("toggleFields")}
                </summary>
                <div className={styles.body}>
                    <dl className={styles.fields}>
                        {rows.map(([key, value]) => (
                            <div key={key} className={styles.row}>
                                <dt className={styles.label}>
                                    {t(`fields.${key}`)}
                                </dt>
                                <dd className={styles.value}>{value}</dd>
                            </div>
                        ))}
                    </dl>
                    <button
                        type="button"
                        className="button secondary"
                        onClick={handleCopy}
                    >
                        {copied === "copied" ? t("copied") : t("copyFields")}
                    </button>
                    {copied === "failed" && (
                        <p className={styles.subtext}>{t("copyFailed")}</p>
                    )}
                </div>
            </details>
            {!isAgg && (
                <div className={styles.linkRow}>
                    <a
                        className={styles.link}
                        href={DBP_LINK.url}
                        target="_blank"
                        rel="noopener noreferrer"
                    >
                        {t(DBP_LINK.labelKey)}
                    </a>
                    <p className={styles.subtext}>{t(DBP_LINK.noteKey)}</p>
                </div>
            )}
        </aside>
    );
}
