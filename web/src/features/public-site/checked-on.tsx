import {
    quarantineMessage,
    uniqueReviewNotices,
    type ActiveRuleReview,
} from "@/lib/content/impact";
import { formatDay } from "@/lib/format/time";
import { checkedOnDay, type MarketRuleBook } from "@/lib/market-rules";
import styles from "./market-page.module.css";

export function CheckedOn({
    day,
    rules,
}: {
    day: string;
    rules?: MarketRuleBook;
}) {
    const readOn = checkedOnDay(day, rules);
    return (
        <>
            Metinlerle son karşılaştırma:{" "}
            <time dateTime={readOn}>{formatDay("tr", readOn)}</time>
        </>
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
                    <a href={notice.gazetteUrl}>Resmî Gazete</a>
                </p>
            ))}
        </div>
    );
}
