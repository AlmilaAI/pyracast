import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import type { RuleData } from "@/lib/market-rules";
import { marketPages } from "@/lib/public-metadata";
import styles from "./guide-index.module.css";
import { GuideTopics, type Topic } from "./guide-topics";
import { SiteShell } from "./site-shell";

function buildTopics(
    articles: readonly GuideArticle[],
    ruleData: RuleData,
    day: string,
): Topic[] {
    const grouped = new Map<string, Topic>();
    const add = (
        id: string,
        title: string,
        entry: Topic["entries"][number],
    ) => {
        let topic = grouped.get(id);
        if (!topic) {
            topic = { id, title, entries: [] };
            grouped.set(id, topic);
        }
        topic.entries.push(entry);
    };

    for (const { meta } of articles) {
        const localData = articleLocalData(meta);
        const resolve = (text: string) =>
            withFigures(text, ruleData, day, localData);
        const topic = meta.topic
            ? { id: meta.topic.id, title: resolve(meta.topic.title) }
            : { id: "rehberler", title: "Rehberler" };
        const questions = meta.questions ?? [
            { question: meta.title, type: "Rehber" },
        ];
        for (const q of questions) {
            add(topic.id, topic.title, {
                question: resolve(q.question),
                type: resolve(q.type),
                href:
                    q.href ??
                    (q.anchor ? `${meta.path}#${q.anchor}` : meta.path),
            });
        }
    }
    return [...grouped.values()];
}

export function GuideIndex({
    articles,
    ruleData,
    day,
}: {
    articles: readonly GuideArticle[];
    ruleData: RuleData;
    day: string;
}) {
    return (
        <SiteShell language="tr" page="guideIndex">
            <main id="main-content" tabIndex={-1} className={styles.index}>
                <header>
                    <div>
                        <p>Güneş santralleri için</p>
                        <h1>{marketPages.guideIndex.title}</h1>
                    </div>
                    <svg
                        width="180"
                        height="108"
                        viewBox="0 0 180 108"
                        aria-hidden="true"
                    >
                        <path
                            d="M50 55a42 42 0 0 1 84 0Z"
                            fill="var(--amber)"
                        />
                        <path
                            d="M7 55H173"
                            stroke="currentColor"
                            strokeDasharray="3 4"
                        />
                        <path d="M34 61H171L147 99H10Z" fill="currentColor" />
                        <path
                            d="M68 61 44 99M102 61 78 99M136 61 112 99M20 80H160"
                            stroke="var(--paper)"
                            strokeWidth="2"
                        />
                    </svg>
                </header>
                <GuideTopics topics={buildTopics(articles, ruleData, day)} />
            </main>
        </SiteShell>
    );
}
