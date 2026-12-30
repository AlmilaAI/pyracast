import {
    quarantineMessage,
    uniqueReviewNotices,
    type ActiveRuleReview,
} from "@/lib/content/impact";
import { formatDay } from "@/lib/format/time";
import styles from "./market-page.module.css";

export function GuideDates({
    published,
    updated,
}: {
    published: string;
    updated: string;
}) {
    const label = updated > published ? "Güncellendi" : "Yayımlandı";
    return (
        <span>
            {label}: <time dateTime={updated}>{formatDay("tr", updated)}</time>
        </span>
    );
}

export function QuarantineBanner({
    reviews,
    compact = false,
}: {
    reviews: readonly ActiveRuleReview[];
    compact?: boolean;
}) {
    const notices = uniqueReviewNotices(reviews);
    if (notices.length === 0) return null;
    return (
        <div
            role="status"
            className={compact ? styles.quarantineCompact : styles.quarantine}
        >
            {notices.map((notice) => (
                <p key={`${notice.since}|${notice.gazetteUrl}`}>
                    <strong>{quarantineMessage(notice.since)}</strong>{" "}
                    <a href={notice.gazetteUrl}>Resmî kaynak</a>
                </p>
            ))}
        </div>
    );
}
