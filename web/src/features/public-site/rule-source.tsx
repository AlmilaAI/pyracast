import type { MarketRule } from "@/lib/market-rules";
import styles from "./market-page.module.css";

export function RuleSource({
    rule: { source, article },
}: {
    rule: Pick<MarketRule, "source" | "article">;
}) {
    return (
        <a className={styles.source} href={source.url}>
            {source.title}, {article}
        </a>
    );
}
