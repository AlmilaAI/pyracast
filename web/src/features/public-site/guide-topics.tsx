"use client";

import { useState } from "react";
import styles from "./guide-index.module.css";

export type Topic = {
    id: string;
    title: string;
    entries: { question: string; type: string; href: string }[];
};

export function GuideTopics({ topics }: { topics: Topic[] }) {
    const [typed, setTyped] = useState("");
    const query = typed.trim().toLocaleLowerCase("tr");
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
    return (
        <>
            {topics.some((group) => group.entries.length > 8) ||
            topics.length > 1 ? (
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
            {!groups.length && (
                <p role="status">Bu aramayla eşleşen bir soru yok.</p>
            )}
            {groups.length > 1 && (
                <nav aria-label="Konular">
                    {groups.map((group) => (
                        <a key={group.id} href={`#${group.id}`}>
                            {group.title}
                        </a>
                    ))}
                </nav>
            )}
            {groups.map(({ id, title, entries }) => (
                <section id={id} key={id}>
                    <h2>{title}</h2>
                    <ul>
                        {entries.map(({ type, href, question }) => (
                            <li key={`${href}:${question}`}>
                                <a href={href}>
                                    <span>{type}</span>
                                    {question}
                                    <b aria-hidden="true">→</b>
                                </a>
                            </li>
                        ))}
                    </ul>
                </section>
            ))}
        </>
    );
}
