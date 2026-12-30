import { clippingLabPath, clippingLabTitle } from "@/lib/clipping-lab-metadata";
import {
    forecastFilePath,
    forecastFileTitle,
} from "@/lib/forecast-file-metadata";
import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { allBlocksOf } from "@/lib/content/impact";
import {
    instrumentSlugs,
    kupstPath,
    type InstrumentName,
} from "@/lib/content/paths";
import type { RuleData } from "@/lib/market-rules";
import {
    calculatorHubPath,
    guideListPath,
    marketPages,
    publicPath,
    siteOrigin,
} from "@/lib/public-metadata";
import styles from "./guide-index.module.css";
import {
    GuideTopics,
    type CalculatorLink,
    type EditorialCard,
    type Topic,
} from "./guide-topics";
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
            ...[
                { title: clippingLabTitle, path: clippingLabPath },
                { title: forecastFileTitle, path: forecastFilePath },
                marketPages.outageCalculator,
                marketPages.selfConsumptionCalculator,
            ].map(({ title, path }, index) => ({
                "@type": "ListItem",
                position: articles.length + index + 1,
                name: title,
                url: siteOrigin + path,
            })),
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
        type: "Hesaplayıcı",
        href: clippingLabPath,
    });
    add("toplayici", "Toplayıcı ve arıza bildirimi", {
        question:
            "Arıza oldu: kime, kaça kadar haber vermeliyim, hangi saat hâlâ düzeltilebilir?",
        type: "Hesaplayıcı",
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
        type: "Hesaplayıcı",
        href: marketPages.selfConsumptionCalculator.path,
    });
    return [...grouped.values()];
}

function hasSection(article: GuideArticle, id: string): boolean {
    return article.sections.some((section) => section.id === id);
}

function buildFeaturedCards(
    articles: readonly GuideArticle[],
    ruleData: RuleData,
    day: string,
): EditorialCard[] {
    const bySlug = new Map(
        articles.map((article) => [article.meta.slug, article]),
    );
    const kgup = bySlug.get("kgup");
    const accuracy = bySlug.get("gecmis-gunleri-nasil-hesapliyoruz");
    const aggregator = bySlug.get("toplayiciyla-calisan-ges");
    const imbalance = bySlug.get("enerji-dengesizligi");
    const unlicensedTenYear = bySlug.get("lisanssiz-ges-10-yil-sonrasi");
    const ges2027 = bySlug.get("ges-2027-degisiklikleri");
    const resolve = (text: string) => withFigures(text, ruleData, day);
    const cards: EditorialCard[] = [];

    if (kgup) {
        cards.push({
            stem: "kgup-kapak",
            eyebrow: "KGÜP ve piyasa saatleri",
            title: "KGÜP saat kaça kadar verilir ve düzeltilir?",
            summary: resolve(
                "{rule:plan.firstNotice} ilk bildirim, GİP kapısı ve teslimattan {rule:plan.frozenBeforeDelivery} önce kilitlenen saatler.",
            ),
            href: kgup.meta.path,
            keywords:
                "kgüp eak göp gip tpys üretim planı bildirim saati düzeltme",
        });
    }

    if (accuracy) {
        cards.push({
            stem: "tahmin-dogruluk-kapak",
            eyebrow: "Tahmin doğruluğu",
            title: "Tahmin doğruluğu dürüstçe nasıl ölçülür?",
            summary:
                "Gün ışığı hatası, kesim saati ve duruşları ayırarak tahmin sağlayıcılarını kıyaslayın.",
            href: accuracy.meta.path,
            keywords:
                "tahmin doğruluğu ölçüm kör deneme kesim saati geçmiş günler yöntem",
        });
    } else {
        cards.push({
            stem: "tahmin-dogruluk-kapak",
            eyebrow: "Tahmin ve dosya testi",
            title: "24 saatlik tahmini Excel şablonunuzda deneyin",
            summary:
                "Saatlik MWh sütununu ve örnek Excel dosyasını yapıştırıp biçim hatalarını yakalayın.",
            href: forecastFilePath,
            keywords: "excel şablon mwh ondalık dosya testi sütun tahmin",
        });
    }

    if (aggregator) {
        cards.push({
            stem: "toplayici-ges-kapak",
            eyebrow: "Toplayıcı ve sorumluluk",
            title: "Toplayıcıyla çalışan GES’te sorumluluk kimde?",
            summary:
                "Sözleşme, toplu KÜPST, dengesizlik paylaşımı ve DBP arıza bildirimi sınırları.",
            href: aggregator.meta.path,
            keywords:
                "toplayıcı dsg sözleşme toplu küpst dengesizlik dbp arıza",
        });
    } else if (imbalance && hasSection(imbalance, "dsg-kim-tasir")) {
        cards.push({
            stem: "toplayici-ges-kapak",
            eyebrow: "Toplayıcı ve DSG",
            title: "Dengesizliği ve KÜPST’yi grupta kim taşır?",
            summary:
                "Toplayıcı ve denge grubunda sapma paylaşımı, sözleşme ve sorumluluk sınırı.",
            href: `${imbalance.meta.path}#dsg-kim-tasir`,
            keywords:
                "toplayıcı dsg dengeden sorumlu grup küpst dengesizlik sözleşme",
        });
    }

    if (unlicensedTenYear) {
        cards.push({
            stem: "lisanssiz-10-yil-kapak",
            eyebrow: "Lisanssız 10 yıl sonrası",
            title: "Lisanssız GES’te 10 yıl bitince ne olur?",
            summary:
                "YEKDEM sonrası gelir hesabı, lisanslıya geçiş eşiği ve toplayıcılık şartları.",
            href: unlicensedTenYear.meta.path,
            keywords:
                "lisanssız 10 yıl yekdem sonrası mahsuplaşma lisans geçişi",
        });
    } else if (ges2027 && hasSection(ges2027, "lisanssiz-santraller")) {
        cards.push({
            stem: "lisanssiz-10-yil-kapak",
            eyebrow: "Lisanssız 10 yıl sonrası",
            title: "Lisanssız GES’te 10 yıl sonrası ve 2027 takvimi",
            summary:
                "10 yıl dolunca satış sınırı, mahsuplaşma ve lisanssız santral geçiş kuralları.",
            href: `${ges2027.meta.path}#lisanssiz-santraller`,
            keywords:
                "lisanssız 10 yıl yekdem sonrası 2027 mahsuplaşma satış sınırı",
        });
    }

    return cards;
}

function hasCalculatorBlock(
    article: GuideArticle | undefined,
    instrument: InstrumentName,
    legacyKind: "kupst" | "imbalance",
): boolean {
    if (!article) return false;
    return allBlocksOf(article).some(
        (block) =>
            (block.tag === "instrument" && block.name === instrument) ||
            (block.tag === "calc" && block.inputs.kind === legacyKind),
    );
}

function buildCalculators(articles: readonly GuideArticle[]): CalculatorLink[] {
    const bySlug = new Map(
        articles.map((article) => [article.meta.slug, article]),
    );
    const items: CalculatorLink[] = [
        {
            label: "Tüm hesaplayıcılar",
            // Browsers that kept the old permanent redirect of the bare path come back here.
            href: `${calculatorHubPath}?liste=1`,
            keywords: "tüm hesaplayıcılar hesapla araçlar",
        },
    ];
    const kupst = bySlug.get(instrumentSlugs["kupst-instrument"]);
    if (hasCalculatorBlock(kupst, "kupst-instrument", "kupst")) {
        items.push({
            label: "KÜPST hesaplayıcı",
            href: kupstPath,
            keywords: "küpst sapma bedel ceza oran üretim planı",
        });
    }
    const imbalance = bySlug.get(instrumentSlugs["imbalance-instrument"]);
    if (
        imbalance &&
        hasCalculatorBlock(imbalance, "imbalance-instrument", "imbalance")
    ) {
        items.push({
            label: "Enerji dengesizliği",
            href: imbalance.meta.path,
            keywords: "dengesizlik maliyeti ptf smf uzlaştırma",
        });
    }
    items.push(
        {
            label: "Tahmin dosyası testi",
            href: forecastFilePath,
            keywords: "excel şablon mwh ondalık yapıştırma sütun tahmin",
        },
        {
            label: "Arıza ve DBP",
            href: marketPages.outageCalculator.path,
            keywords: "arıza kesinti inverter köşk dbp bildirim gip kgüp",
        },
        {
            label: "Öz tüketim",
            href: marketPages.selfConsumptionCalculator.path,
            keywords: "öz tüketim yük kaydırma lisanssız mahsuplaşma kwh",
        },
        {
            label: "Kırpma (DC/AC)",
            href: clippingLabPath,
            keywords: "kırpma clipping inverter ac dc kayıp",
        },
    );
    return items;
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
    const calculators = buildCalculators(articles);
    const featured = buildFeaturedCards(articles, ruleData, day);
    const topics = buildTopics(articles, ruleData, day);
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
                            <h1>Rehberler</h1>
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
                        calculators={calculators}
                        featured={featured}
                        topics={topics}
                    />
                </main>
            </SiteShell>
        </>
    );
}
