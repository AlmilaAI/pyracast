import type { MarketRule } from "@/lib/market-rules";

export function Article({ rule: { source, article } }: { rule: MarketRule }) {
    const [short] = /^madde \S+( \(\p{Ll}\))?/u.exec(article) ?? [article];
    return (
        <a href={source.url} title={article}>
            {short}
        </a>
    );
}
