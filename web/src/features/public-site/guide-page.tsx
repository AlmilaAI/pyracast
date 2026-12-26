import type { GuideArticle } from "@/lib/content/blocks";
import {
    articleLocalData,
    findImbalanceExampleInput,
    findKupstExampleInput,
    withFigures,
} from "@/lib/content/figures";
import { articleReviews } from "@/lib/content/impact";
import type { RuleData } from "@/lib/market-rules";
import { publicPath } from "@/lib/public-metadata";
import { CheckedOn, QuarantineBanner } from "./checked-on";
import { GuideBlocks } from "./guide-blocks";
import styles from "./guide.module.css";
import { GuideDropdown, GuideMenu } from "./guide-menu";
import { MarketArticleData } from "./market-article-data";
import { SiteShell } from "./site-shell";

export function GuidePage({
    article,
    ruleData,
    day,
}: {
    article: GuideArticle;
    ruleData: RuleData;
    day: string;
}) {
    const { meta, answer, exercise, sections, closing } = article;
    const localData = articleLocalData(meta);
    const kupstInput = findKupstExampleInput(meta, ruleData);
    const imbalanceInput = findImbalanceExampleInput(meta, ruleData);
    const resolve = (text: string) =>
        withFigures(text, ruleData, day, localData);
    const titledSections = sections.map((section) => ({
        ...section,
        title: resolve(section.title),
    }));
    const exerciseTitle = exercise ? resolve(exercise.title) : undefined;
    const exerciseHasOwnHeading =
        exercise?.blocks[0]?.tag === "calc" && !exercise.blocks[0].folded;
    const tocItems = [
        ...(exercise && exerciseTitle
            ? [{ id: exercise.id, title: exerciseTitle }]
            : []),
        ...titledSections.map(({ id, title }) => ({ id, title })),
    ];
    const checked = <CheckedOn day={day} rules={ruleData.rules} />;
    const reviews = articleReviews(article, ruleData);
    const blockProps = { ruleData, day, localData, kupstInput, imbalanceInput };

    return (
        <>
            <MarketArticleData
                article={article}
                ruleData={ruleData}
                day={day}
            />
            <SiteShell
                language="tr"
                page="guide"
                languageHref={`${publicPath("en", "home")}?language=en`}
                adaptiveSurface
            >
                <main id="main-content" tabIndex={-1} className={styles.page}>
                    <nav className={styles.bar} aria-label="Rehber menüsü">
                        <a href={publicPath("tr", "guideIndex")}>
                            ← Tüm rehberler
                        </a>
                        <GuideDropdown label="İçindekiler" items={tocItems} />
                        <span>{checked}</span>
                    </nav>
                    <QuarantineBanner reviews={reviews} />
                    <div className={styles.lead}>
                        <header>
                            <h1>{resolve(meta.title)}</h1>
                            <GuideBlocks {...blockProps} blocks={answer} />
                        </header>
                        {exercise && (
                            <section id={exercise.id}>
                                {!exerciseHasOwnHeading && exerciseTitle && (
                                    <h2>{exerciseTitle}</h2>
                                )}
                                <GuideBlocks
                                    {...blockProps}
                                    blocks={exercise.blocks}
                                />
                            </section>
                        )}
                    </div>
                    <p className={styles.date}>{checked}</p>
                    <div className={styles.reading}>
                        <nav
                            aria-label="İçindekiler"
                            className={styles.contents}
                        >
                            <strong>İçindekiler</strong>
                            <GuideMenu items={tocItems} />
                        </nav>
                        <article>
                            {titledSections.map(({ id, title, blocks }) => (
                                <section key={id} id={id}>
                                    <h2>{title}</h2>
                                    <GuideBlocks
                                        {...blockProps}
                                        blocks={blocks}
                                    />
                                </section>
                            ))}
                            {(closing.length > 0 || meta.next) && (
                                <div className={styles.end}>
                                    {closing.length > 0 && (
                                        <GuideBlocks
                                            {...blockProps}
                                            blocks={closing}
                                        />
                                    )}
                                    {meta.next && (
                                        <a href={meta.next.href}>
                                            {resolve(meta.next.question)} →
                                        </a>
                                    )}
                                </div>
                            )}
                        </article>
                    </div>
                </main>
            </SiteShell>
        </>
    );
}
