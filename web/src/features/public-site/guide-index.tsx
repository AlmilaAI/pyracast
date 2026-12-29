import { clippingLabPath, clippingLabTitle } from "@/lib/clipping-lab-metadata";
import {
    forecastFilePath,
    forecastFileTitle,
} from "@/lib/forecast-file-metadata";
import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import type { RuleData } from "@/lib/market-rules";
import {
    guideListPath,
    marketPages,
    publicPath,
    siteOrigin,
} from "@/lib/public-metadata";
import styles from "./guide-index.module.css";
import { GuideTopics, type Topic } from "./guide-topics";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

function GuideIndexData({
    articles,
    ruleData,
    day,
}: {
    articles: readonly GuideArticle[];
    ruleData: RuleData;
    day: string;
}) {
    const url = `${siteOrigin}${guideListPath}`;
    const itemList = {
        "@type": "ItemList",
        itemListElement: [
            ...articles.map(({ meta }, index) => ({
                "@type": "ListItem",
                position: index + 1,
                name: withFigures(
                    meta.title,
                    ruleData,
                    day,
                    articleLocalData(meta),
                ),
                url: `${siteOrigin}${meta.path}`,
            })),
            {
                "@type": "ListItem",
                position: articles.length + 1,
                name: clippingLabTitle,
                url: `${siteOrigin}${clippingLabPath}`,
            },
            {
                "@type": "ListItem",
                position: articles.length + 2,
                name: forecastFileTitle,
                url: `${siteOrigin}${forecastFilePath}`,
            },
        ],
    };
    const collectionPage = {
        "@type": "CollectionPage",
        "@id": `${url}#collection`,
        name: marketPages.guideIndex.title,
        description: marketPages.guideIndex.description,
        url,
        inLanguage: "tr",
        isPartOf: { "@id": `${siteOrigin}/#website` },
        publisher: { "@id": `${siteOrigin}/#organization` },
        mainEntity: itemList,
    };
    const breadcrumbList = {
        "@type": "BreadcrumbList",
        itemListElement: [
            {
                "@type": "ListItem",
                position: 1,
                name: "Ana sayfa",
                item: `${siteOrigin}${publicPath("tr", "home")}`,
            },
            {
                "@type": "ListItem",
                position: 2,
                name: "Rehberler",
                item: url,
            },
        ],
    };
    return (
        <StructuredData data={{ "@graph": [collectionPage, breadcrumbList] }} />
    );
}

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
    add("plan", "Üretim planı ve KÜPST", {
        question: clippingLabTitle,
        type: "Deney",
        href: clippingLabPath,
    });
    add("toplayici", "Toplayıcı ve arıza bildirimi", {
        question:
            "Köşk veya inverter arızasında hangi saatler açık, DBP süresi ne zaman biter?",
        type: "Arıza simülatörü",
        href: marketPages.outageCalculator.path,
    });
    add("kgup", "KGÜP ve piyasa saatleri", {
        question:
            "24 saatlik tahmin sütunu ve Excel dosyası kendi şablonuma sorunsuz yapışır mı?",
        type: "Excel testi",
        href: forecastFilePath,
    });
    add("lisanssiz", "Lisanssız GES ve öz tüketim", {
        question: "Güneş varken hangi yükü hangi saatte çalıştırmalıyım?",
        type: "Öz tüketim simülatörü",
        href: marketPages.selfConsumptionCalculator.path,
    });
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
        <>
            <GuideIndexData articles={articles} ruleData={ruleData} day={day} />
            <SiteShell language="tr" page="guideIndex">
                <main id="main-content" tabIndex={-1} className={styles.index}>
                    <link
                        rel="stylesheet"
                        href={
                            "/solar/guides.css?v=" +
                            (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                        }
                        precedence="default"
                    />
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
                            <path
                                d="M34 61H171L147 99H10Z"
                                fill="currentColor"
                            />
                            <path
                                d="M68 61 44 99M102 61 78 99M136 61 112 99M20 80H160"
                                stroke="var(--paper)"
                                strokeWidth="2"
                            />
                        </svg>
                    </header>
                    <GuideTopics
                        topics={buildTopics(articles, ruleData, day)}
                    />
                </main>
            </SiteShell>
        </>
    );
}
