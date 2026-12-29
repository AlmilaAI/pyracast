"use client";

import { useState } from "react";
import { GuideCover, type GuideCoverStem } from "./guide-cover";
import styles from "./guide-index.module.css";

export type EditorialCard = {
    stem: GuideCoverStem;
    eyebrow: string;
    title: string;
    summary: string;
    href: string;
    keywords: string;
};

export type Topic = {
    id: string;
    title: string;
    entries: { question: string; type: string; href: string }[];
};

export function GuideTopics({
    featured = [],
    topics,
}: {
    featured?: EditorialCard[];
    topics: Topic[];
}) {
    const [typed, setTyped] = useState("");
    const query = typed.trim().toLocaleLowerCase("tr");
    const visibleCards = query
        ? featured.filter((card) =>
              `${card.eyebrow} ${card.title} ${card.summary} ${card.keywords}`
                  .toLocaleLowerCase("tr")
                  .includes(query),
          )
        : featured;
    const groups = query
        ? topics
              .map((group) => ({
                  ...group,
                  entries: group.entries.filter(({ type, question }) =>
                      `${group.title} ${type} ${question}`
                          .toLocaleLowerCase("tr")
                          .includes(query),
                  ),
              }))
              .filter((group) => group.entries.length)
        : topics;
    const hasSearch =
        featured.length > 0 ||
        topics.some((group) => group.entries.length > 8) ||
        topics.length > 1;

    return (
        <>
            {hasSearch ? (
                <label className={styles.search} htmlFor="guide-search">
                    Rehberlerde ara
                    <input
                        id="guide-search"
                        name="q"
                        type="search"
                        value={typed}
                        onChange={(event) => setTyped(event.target.value)}
                    />
                </label>
            ) : null}
            {!visibleCards.length && !groups.length && (
                <p
                    role="status"
                    className={styles.empty}
                    data-testid="guide-search-empty"
                >
                    Bu aramayla eşleşen bir rehber veya soru yok.
                </p>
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
                        <a key={group.id} href={`#${group.id}`}>
                            {group.title}
                        </a>
                    ))}
                </nav>
            )}
            {groups.map(({ id, title, entries }) => (
                <section id={id} key={id} className={styles.topic}>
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
