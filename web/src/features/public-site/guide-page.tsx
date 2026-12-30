import type { ReactNode } from "react";
import { allBlocksOf, kupstCalculatorReviews } from "@/lib/content/impact";
import { kupstPath } from "@/lib/content/paths";
import { KupstCalculator } from "./kupst-calculator";
import { plantFinderCopy } from "./plant-finder-copy";
import { SiteClose } from "./site-close";
import type { GuideArticle } from "@/lib/content/blocks";
import {
    articleLocalData,
    findImbalanceExampleInput,
    findKupstExampleInput,
    withFigures,
} from "@/lib/content/figures";
import { articleReviews } from "@/lib/content/impact";
import {
    kgupAccuracyOpen,
    kgupAccuracyPath,
} from "@/lib/kgup-accuracy-metadata";
import {
    imbalanceCalculatorRuleIds,
    kupstCalculatorRuleIds,
    selectRules,
    type RuleData,
} from "@/lib/market-rules";
import { turkishMethodologyPath } from "@/lib/methodology-metadata";
import { calculatorHubPath, publicPath } from "@/lib/public-metadata";
import { GuideDates, QuarantineBanner } from "./checked-on";
import { GuideBlocks } from "./guide-blocks";
import { GuideCover, guideCoverStemForUrl } from "./guide-cover";
import styles from "./guide.module.css";
import { GuideDropdown, GuideMenu } from "./guide-menu";
import { MarketArticleData } from "./market-article-data";
import { SiteShell } from "./site-shell";

function calculatorData(data: RuleData, ids: readonly string[]): RuleData {
    return {
        market: data.market,
        rules: selectRules(data.rules, ids),
        sources: {},
        observations: {},
    };
}

// Not in the guide's own text, which the feed and the search index repeat.
function AccuracyLink({ from }: { from: string }) {
    if (from !== turkishMethodologyPath || !kgupAccuracyOpen()) return null;
    return (
        <div className={styles.end}>
            <a href={kgupAccuracyPath("tr")}>
                Lisanslı güneş santrallerinde model tahmini ve ilk KGÜP →
            </a>
        </div>
    );
}

export function GuidePage({
    article,
    ruleData,
    day,
    instrument,
    partOf,
}: {
    article: GuideArticle;
    ruleData: RuleData;
    day: string;
    instrument?: ReactNode;
    partOf: (section: string) => ReactNode;
}) {
    const { meta, answer, exercise, sections, closing } = article;
    const hasInstrument = allBlocksOf(article).some(
        (block) => block.tag === "instrument",
    );
    const legacyCalculator =
        meta.path === kupstPath &&
        exercise?.blocks[0]?.tag === "calc" &&
        !hasInstrument;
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
    const dates = (
        <GuideDates published={meta.published} updated={meta.updated} />
    );
    const reviews = articleReviews(article, ruleData);
    const coverStem = meta.cover
        ? guideCoverStemForUrl(meta.cover.url)
        : undefined;
    const calculations = {
        kupst: calculatorData(ruleData, kupstCalculatorRuleIds),
        imbalance: calculatorData(ruleData, imbalanceCalculatorRuleIds),
    };
    const blockProps = {
        calculations,
        ruleData,
        day,
        localData,
        kupstInput,
        imbalanceInput,
        instrument,
    };

    return (
        <>
            {hasInstrument && (
                <>
                    <link
                        rel="preload"
                        href="/solar/dm.woff2"
                        as="font"
                        type="font/woff2"
                        crossOrigin="anonymous"
                    />
                    {meta.headingAccent && (
                        <link
                            rel="preload"
                            href="/solar/nr.woff2"
                            as="font"
                            type="font/woff2"
                            crossOrigin="anonymous"
                        />
                    )}
                </>
            )}
            <MarketArticleData
                article={article}
                ruleData={ruleData}
                day={day}
            />
            <SiteShell
                language="tr"
                page="guide"
                currentPath={meta.path}
                adaptiveSurface={!hasInstrument}
            >
                <main
                    id="main-content"
                    tabIndex={-1}
                    className={styles.page}
                    data-instrument-page={hasInstrument ? "" : undefined}
                >
                    <link
                        rel="stylesheet"
                        href={
                            "/solar/guides.css?v=" +
                            (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                        }
                        precedence="default"
                    />
                    <div data-guide-progress="" aria-hidden="true" />
                    <nav className={styles.bar} aria-label="Rehber menüsü">
                        {meta.path.startsWith(calculatorHubPath) ? (
                            <a href={calculatorHubPath}>← Hesaplayıcılar</a>
                        ) : (
                            <a href={publicPath("tr", "guideIndex")}>
                                ← Tüm rehberler
                            </a>
                        )}
                        <GuideDropdown label="İçindekiler" items={tocItems} />
                    </nav>
                    <QuarantineBanner reviews={reviews} />
                    <div className={styles.lead}>
                        <header>
                            <h1>
                                {resolve(meta.heading ?? meta.title)}
                                {meta.headingAccent && (
                                    <>
                                        {" "}
                                        <em>{resolve(meta.headingAccent)}</em>
                                    </>
                                )}
                            </h1>
                            <div className={styles.date}>{dates}</div>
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
                                {legacyCalculator && (
                                    <details
                                        id="gunluk-hesap"
                                        className={styles.legacyCalculator}
                                    >
                                        <summary>Tüm günü hesaplayın</summary>
                                        <KupstCalculator
                                            today={day}
                                            ruleData={calculations.kupst}
                                            reviews={kupstCalculatorReviews(
                                                ruleData,
                                            )}
                                        />
                                    </details>
                                )}
                            </section>
                        )}
                    </div>
                    {coverStem && (
                        <GuideCover
                            stem={coverStem}
                            band
                            alt={meta.cover?.alt ?? ""}
                            sizes="(min-width: 78rem) 1144px, 100vw"
                            className={styles.coverBand}
                        />
                    )}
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
                                    {partOf(id)}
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
                            <AccuracyLink from={meta.path} />
                        </article>
                    </div>
                    <SiteClose tr copy={plantFinderCopy.tr} />
                </main>
            </SiteShell>
        </>
    );
}
