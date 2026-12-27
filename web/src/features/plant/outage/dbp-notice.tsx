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

// The platform form's fields, in its order.
type Field =
    | "facility"
    | "eic"
    | "uevcb"
    | "plannedUnplanned"
    | "faultMaintenance"
    | "eventStatus"
    | "startDate"
    | "endDate"
    | "availableCapacity"
    | "unavailableCapacity"
    | "description";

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
    const known = notice.rows.flatMap((row) => row.unavailable_mw ?? []);
    const lossMw =
        (isAgg || notice.certainty === "required") && known.length
            ? Math.max(...known)
            : null;
    const lossLead = isAgg
        ? notice.overlaps
            ? "aggregatorOverlap"
            : "aggregatorLoss"
        : notice.overlaps
          ? "requiredOverlap"
          : "requiredPlant";
    const lead =
        lossMw !== null
            ? t(lossLead, { mw: recorded(lossMw) })
            : t(isAgg ? "aggregator" : "possiblePlant");

    const faultKind =
        outage.kind === "maintenance"
            ? "maintenance"
            : FAULT_KINDS.has(outage.kind)
              ? "fault"
              : "other";
    const startValue = (iso: string, byDay: boolean) => {
        const ms = Date.parse(iso);
        return byDay
            ? t("enterHourOnDbp", { date: fmtIst(ms, true) })
            : fmtIst(ms, false);
    };
    // A day's edge is the midnight that closes it: the date is the last day out.
    const endValue = (iso: string | null, byDay: boolean) => {
        if (iso === null) {
            return notice.return_on
                ? t("enterReturnHourOnDbp", {
                      date: notice.return_on.split("-").reverse().join("/"),
                  })
                : t("enterEndHourOnDbp");
        }
        return startValue(
            byDay ? new Date(Date.parse(iso) - 1).toISOString() : iso,
            byDay,
        );
    };
    const desc = [outage.title.trim(), outage.notes.trim()]
        .filter(Boolean)
        .join(" — ");
    // The event, one block for each capacity row, the description.
    const blocks: (readonly (readonly [Field, string])[])[] = [
        [
            ["facility", notice.facility],
            ["eic", notice.eic ?? missing],
            ["uevcb", notice.uevcb ?? missing],
            ["plannedUnplanned", t(notice.planned ? "planned" : "unplanned")],
            ["faultMaintenance", t(faultKind)],
            ["eventStatus", t("active")],
        ],
        ...notice.rows.map(
            (row) =>
                [
                    ["startDate", startValue(row.starts_at, row.starts_by_day)],
                    ["endDate", endValue(row.ends_at, row.ends_by_day)],
                    ["availableCapacity", mwCell(row.available_mw)],
                    ["unavailableCapacity", mwCell(row.unavailable_mw)],
                ] as const,
        ),
        [["description", desc || missing]],
    ];

    const handleCopy = () => {
        const text = blocks
            .map((block) =>
                block.map(([k, v]) => `${t(`fields.${k}`)}: ${v}`).join("\n"),
            )
            .join("\n\n");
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
                        {blocks.flatMap((block, index) =>
                            block.map(([key, value], place) => (
                                <div
                                    key={`${index}-${key}`}
                                    className={
                                        index && !place
                                            ? `${styles.row} ${styles.block}`
                                            : styles.row
                                    }
                                >
                                    <dt className={styles.label}>
                                        {t(`fields.${key}`)}
                                    </dt>
                                    <dd className={styles.value}>{value}</dd>
                                </div>
                            )),
                        )}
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
