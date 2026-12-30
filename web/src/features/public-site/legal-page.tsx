import { homeCopy, type PublicLanguage } from "./home-copy";
import { contactCopy } from "./contact-copy";
import { trialPaths } from "@/lib/trial-metadata";
import { formatDay } from "@/lib/format/time";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { ContactEmail, ContactText } from "@/ui/contact-email";
import { ArticlePage } from "./article-page";
import { ContactCopyButton } from "./contact-copy-button";
import type { LegalContent, LegalTable, PublicOperator } from "./legal-copy";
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

function ContactOpening({
    language,
    operator,
}: {
    language: PublicLanguage;
    operator: PublicOperator;
}) {
    const copy = contactCopy[language];
    return (
        <div className={styles.contactOpening}>
            <section className={styles.contactSectionFirst}>
                <h2>{copy.draftsTitle}</h2>
                <div className={styles.contactDraftGrid}>
                    {copy.drafts.map((draft) => (
                        <article
                            key={draft.id}
                            className={styles.contactDraftCard}
                        >
                            <h3>{draft.intent}</h3>
                            <p>{draft.description}</p>
                            <p className={styles.contactDraftAction}>
                                <ContactEmail
                                    label={draft.action}
                                    subject={draft.subject}
                                    body={draft.body}
                                />
                            </p>
                        </article>
                    ))}
                </div>
            </section>
            <address className={styles.contactAddress}>
                <ContactEmail />
                <ContactCopyButton
                    label={copy.copyAction}
                    copiedText={copy.copyCopied}
                    failedText={copy.copyFailed}
                    manualLabel={copy.copyManualLabel}
                />
                {operator.phone && (
                    <a href={`tel:${operator.phone.replace(/\s/gu, "")}`}>
                        {operator.phone}
                    </a>
                )}
            </address>
        </div>
    );
}

function ContactPractices({ language }: { language: PublicLanguage }) {
    const copy = contactCopy[language];
    return (
        <div className={styles.contactPractices}>
            <h3>{copy.practicesTitle}</h3>
            <dl className={styles.legalFacts}>
                {copy.practices.map((practice) => (
                    <div key={practice.label}>
                        <dt>{practice.label}</dt>
                        <dd>{practice.detail}</dd>
                    </div>
                ))}
            </dl>
        </div>
    );
}

export function LegalPage({
    language,
    kind,
    operator,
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
                kind === "contact" ? (
                    <ContactOpening language={language} operator={operator} />
                ) : (
                    summary &&
                    summaryTitle && (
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
                    )
                )
            }
            sections={sections.map((section) => ({
                id: section.id,
                title: section.title,
                content: (
                    <>
                        <LegalText {...section} />
                        {kind === "contact" && section.id === "operator" && (
                            <ContactPractices language={language} />
                        )}
                    </>
                ),
            }))}
            closing={
                <>
                    {kind === "contact" && (
                        <p className={styles.proofRequest}>
                            <a href={proofRequestPath(language)}>
                                {copy.proofRequestLink}{" "}
                                <span aria-hidden="true">→</span>
                            </a>
                            <a href={trialPaths[language]}>
                                {copy.trialLink}{" "}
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
