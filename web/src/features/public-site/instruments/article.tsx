import { formatDay } from "@/lib/format/time";
import type { MarketRule } from "@/lib/market-rules";

export function Article({
    rule: { source, article, validFrom },
}: {
    rule: MarketRule;
}) {
    const [short] = /^madde \S+( \(\p{Ll}\))?/u.exec(article) ?? [article];
    return (
        <a
            href={source.url}
            title={`${source.title} · ${article} · ${formatDay("tr", validFrom)}`}
        >
            {short}
        </a>
    );
}
