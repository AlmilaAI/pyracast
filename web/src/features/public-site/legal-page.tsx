import { homeCopy, type PublicLanguage } from "./home-copy";
import { formatDay } from "@/lib/format/time";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { ContactEmail, ContactText } from "@/ui/contact-email";
import { ArticlePage } from "./article-page";
import type { LegalContent, LegalTable } from "./legal-copy";
import styles from "./legal-page.module.css";

function LegalTableView({ table }: { table: LegalTable }) {
    return (
        <table className={styles.legalTable}>
            {table.caption && <caption>{table.caption}</caption>}
            <thead>
                <tr>
                    {table.columns.map((column) => (
                        <th key={column} scope="col">
                            {column}
                        </th>
                    ))}
                </tr>
            </thead>
            <tbody>
                {table.rows.map((row, rowIndex) => (
                    <tr key={rowIndex}>
                        {row.map((cell, cellIndex) =>
                            cellIndex === 0 ? (
                                <th key={cellIndex} scope="row">
                                    <ContactText text={cell} />
                                </th>
                            ) : (
                                <td key={cellIndex}>
                                    <span
                                        className={styles.cellLabel}
                                        aria-hidden="true"
                                    >
                                        {table.columns[cellIndex]}
                                    </span>
                                    <span
                                        className={
                                            table.smallColumn === cellIndex
                                                ? styles.cellSmall
                                                : styles.cellValue
                                        }
                                    >
                                        <ContactText text={cell} />
                                    </span>
                                </td>
                            ),
                        )}
                    </tr>
                ))}
            </tbody>
        </table>
    );
}

function LegalText({
    paragraphs,
    bullets,
    facts,
    table,
    note,
    links,
}: LegalContent["sections"][number]) {
    return (
        <>
            {paragraphs?.map((paragraph) => (
                <p key={paragraph}>
                    <ContactText text={paragraph} />
                </p>
            ))}
            {bullets && (
                <ul>
                    {bullets.map((bullet) => (
                        <li key={bullet}>
                            <ContactText text={bullet} />
                        </li>
                    ))}
                </ul>
            )}
            {facts && (
                <dl className={styles.legalFacts}>
                    {facts.map((fact) => (
                        <div key={fact.label}>
                            <dt>{fact.label}</dt>
                            <dd>
                                {fact.href ? (
                                    <a href={fact.href}>{fact.value}</a>
                                ) : (
                                    <ContactText text={fact.value} />
                                )}
                            </dd>
                        </div>
                    ))}
                </dl>
            )}
            {table && <LegalTableView table={table} />}
            {note && (
                <p>
                    <ContactText text={note} />
                </p>
            )}
            {links?.map((link) => {
                const external = /^https?:\/\//i.test(link.href);
                return (
                    <p key={link.href}>
                        <a
                            href={link.href}
                            rel={external ? "noopener noreferrer" : undefined}
                        >
                            {link.label}
                        </a>
                    </p>
                );
            })}
        </>
    );
}

export function LegalPage({
    language,
    kind,
    title,
    intro,
    updated,
    summaryTitle,
    summary,
    sections,
}: LegalContent & { language: PublicLanguage }) {
    const copy = homeCopy[language];
    return (
        <ArticlePage
            language={language}
            page={kind}
            title={title}
            intro={<p>{intro}</p>}
            dated={
                <>
                    {copy.updated}:{" "}
                    <time dateTime={updated}>
                        {formatDay(language, updated)}
                    </time>
                </>
            }
            summary={
                <aside
                    className={styles.legalSummary}
                    aria-label={summaryTitle}
                >
                    <h2>{summaryTitle}</h2>
                    <ul>
                        {summary.map((line) => (
                            <li key={line}>
                                <ContactText text={line} />
                            </li>
                        ))}
                    </ul>
                </aside>
            }
            sections={sections.map((section) => ({
                id: section.id,
                title: section.title,
                content: <LegalText {...section} />,
            }))}
            closing={
                <>
                    {kind === "contact" && (
                        <p className={styles.proofRequest}>
                            <a href={proofRequestPath(language)}>
                                {copy.proofRequestLink}{" "}
                                <span aria-hidden="true">→</span>
                            </a>
                        </p>
                    )}
                    <p>
                        {copy.contact}: <ContactEmail />
                    </p>
                </>
            }
        />
    );
}
