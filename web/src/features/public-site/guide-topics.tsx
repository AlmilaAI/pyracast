"use client";

import { useEffect, useState } from "react";
import { GuideCover, type GuideCoverStem } from "./guide-cover";
import styles from "./guide-index.module.css";
import { normalizeTurkishSearch } from "./turkish-search";

export type EditorialCard = {
    stem: GuideCoverStem;
    eyebrow: string;
    title: string;
    summary: string;
    href: string;
    keywords: string;
};

export type CalculatorLink = {
    label: string;
    href: string;
    keywords: string;
};

export type Topic = {
    id: string;
    title: string;
    entries: { question: string; type: string; href: string }[];
};

export function GuideTopics({
    calculators = [],
    featured = [],
    topics,
}: {
    calculators?: CalculatorLink[];
    featured?: EditorialCard[];
    topics: Topic[];
}) {
    const [typed, setTyped] = useState("");
    const query = normalizeTurkishSearch(typed);
    const visibleCalculators = query
        ? calculators.filter((item) =>
              normalizeTurkishSearch(`${item.label} ${item.keywords}`).includes(
                  query,
              ),
          )
        : calculators;
    const visibleCards = query
        ? featured.filter((card) =>
              normalizeTurkishSearch(
                  `${card.eyebrow} ${card.title} ${card.summary} ${card.keywords}`,
              ).includes(query),
          )
        : featured;
    const groups = query
        ? topics
              .map((group) => ({
                  ...group,
                  entries: group.entries.filter(({ type, question }) =>
                      normalizeTurkishSearch(
                          `${group.title} ${type} ${question}`,
                      ).includes(query),
                  ),
              }))
              .filter((group) => group.entries.length)
        : topics;
    const hasSearch =
        calculators.length > 0 ||
        featured.length > 0 ||
        topics.some((group) => group.entries.length > 8) ||
        topics.length > 1;

    const topicAnchorId = (id: string) =>
        id === "hesaplayicilar" ? "konu-hesaplayicilar" : id;
    const calculatorsHiddenByFilter =
        Boolean(query) &&
        calculators.length > 0 &&
        visibleCalculators.length === 0;

    useEffect(() => {
        if (!calculatorsHiddenByFilter) return;
        const revealCalculators = () => {
            setTyped("");
            requestAnimationFrame(() => {
                document.getElementById("hesaplayicilar")?.scrollIntoView();
            });
        };
        const onHashChange = () => {
            if (window.location.hash === "#hesaplayicilar") revealCalculators();
        };
        const onClick = (event: MouseEvent) => {
            if (
                event.target instanceof Element &&
                event.target.closest('a[href$="#hesaplayicilar"]')
            )
                revealCalculators();
        };
        window.addEventListener("hashchange", onHashChange);
        document.addEventListener("click", onClick);
        return () => {
            window.removeEventListener("hashchange", onHashChange);
            document.removeEventListener("click", onClick);
        };
    }, [calculatorsHiddenByFilter]);

    return (
        <>
            {hasSearch ? (
                <label className={styles.search} htmlFor="guide-search">
                    Rehberlerde ara
                    <input
                        id="guide-search"
                        name="q"
                        type="search"
                        placeholder="Örn. KGÜP, KÜPST, öz tüketim, arıza"
                        value={typed}
                        onChange={(event) => setTyped(event.target.value)}
                    />
                </label>
            ) : null}
            {!visibleCalculators.length &&
                !visibleCards.length &&
                !groups.length && (
                    <p
                        role="status"
                        className={styles.empty}
                        data-testid="guide-search-empty"
                    >
                        Bu aramayla eşleşen bir rehber veya soru yok.
                    </p>
                )}
            {visibleCalculators.length > 0 && (
                <section
                    id="hesaplayicilar"
                    className={styles.calculators}
                    aria-labelledby="hesaplayicilar-heading"
                    data-testid="guide-calculators-strip"
                >
                    <h2
                        id="hesaplayicilar-heading"
                        className={styles.calculatorsHeading}
                    >
                        Hesaplayıcılar
                    </h2>
                    <ul className={styles.calculatorsList}>
                        {visibleCalculators.map((item) => (
                            <li key={item.href}>
                                <a
                                    href={item.href}
                                    className={styles.calculatorLink}
                                >
                                    {item.label}
                                    <span aria-hidden="true">→</span>
                                </a>
                            </li>
                        ))}
                    </ul>
                </section>
            )}
            {visibleCards.length > 0 && (
                <section
                    className={styles.featured}
                    aria-label="Öne çıkan rehberler"
                    data-testid="guide-editorial-band"
                >
                    <ul className={styles.featuredGrid}>
                        {visibleCards.map((card, index) => (
                            <li key={card.stem} className={styles.featuredItem}>
                                <a
                                    href={card.href}
                                    className={styles.featuredLink}
                                    data-testid={`editorial-card-${card.stem}`}
                                >
                                    <article className={styles.featuredCard}>
                                        <GuideCover
                                            stem={card.stem}
                                            alt=""
                                            priority={index === 0}
                                            sizes="(min-width: 58rem) 208px, (min-width: 24rem) 136px, 100vw"
                                            className={styles.featuredCover}
                                        />
                                        <div className={styles.featuredBody}>
                                            <span
                                                className={
                                                    styles.featuredEyebrow
                                                }
                                            >
                                                {card.eyebrow}
                                            </span>
                                            <h2
                                                className={styles.featuredTitle}
                                            >
                                                {card.title}
                                            </h2>
                                            <p>{card.summary}</p>
                                        </div>
                                    </article>
                                </a>
                            </li>
                        ))}
                    </ul>
                </section>
            )}
            {groups.length > 1 && (
                <nav className={styles.topicNav} aria-label="Konular">
                    {groups.map((group) => (
                        <a key={group.id} href={`#${topicAnchorId(group.id)}`}>
                            {group.title}
                        </a>
                    ))}
                </nav>
            )}
            {groups.map(({ id, title, entries }) => (
                <section
                    id={topicAnchorId(id)}
                    key={id}
                    className={styles.topic}
                >
                    <h2>{title}</h2>
                    <ul className={styles.topicList}>
                        {entries.map(({ type, href, question }) => (
                            <li key={`${href}:${question}`}>
                                <a href={href} className={styles.topicLink}>
                                    <span className={styles.topicType}>
                                        {type}
                                    </span>
                                    {question}
                                    <b
                                        aria-hidden="true"
                                        className={styles.topicArrow}
                                    >
                                        →
                                    </b>
                                </a>
                            </li>
                        ))}
                    </ul>
                </section>
            ))}
        </>
    );
}
