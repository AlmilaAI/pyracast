import type { ReactNode } from "react";
import { publicPath, type PublicPage } from "@/lib/public-metadata";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { SiteShell } from "./site-shell";
import styles from "./public-site.module.css";

type Heading = {
    language: PublicLanguage;
    page?: PublicPage;
    languageHref?: string;
    title: string;
    intro?: ReactNode;
    dated: ReactNode;
};
type ArticleSectionView = { id: string; title: string; content: ReactNode };

export function TitledPage({
    language,
    page,
    languageHref,
    title,
    intro,
    dated,
    children,
}: Heading & { children: ReactNode }) {
    return (
        <SiteShell language={language} page={page} languageHref={languageHref}>
            <main id="main-content" className={styles.legalMain} tabIndex={-1}>
                <a
                    className={styles.backLink}
                    href={publicPath(language, "home")}
                >
                    <span aria-hidden="true">← </span>
                    {homeCopy[language].back}
                </a>
                <header className={styles.legalHeader}>
                    <p className={styles.eyebrow}>Pyracast</p>
                    <h1>{title}</h1>
                    {intro && <div className={styles.legalIntro}>{intro}</div>}
                    <p className={styles.updated}>{dated}</p>
                </header>
                {children}
            </main>
        </SiteShell>
    );
}

export function ArticlePage({
    summary,
    sections,
    closing,
    ...heading
}: Heading & {
    summary?: ReactNode;
    sections: ArticleSectionView[];
    closing: ReactNode;
}) {
    const { contents } = homeCopy[heading.language];
    const showContents = sections.length >= 4;
    return (
        <TitledPage {...heading}>
            {summary}
            <div
                className={
                    showContents ? styles.legalLayout : styles.legalLayoutSingle
                }
            >
                {showContents && (
                    <nav className={styles.contents} aria-label={contents}>
                        <h2>{contents}</h2>
                        <ol>
                            {sections.map((section) => (
                                <li key={section.id}>
                                    <a href={`#${section.id}`}>
                                        {section.title}
                                    </a>
                                </li>
                            ))}
                        </ol>
                    </nav>
                )}
                <div className={styles.legalBody}>
                    {sections.map((section) => (
                        <section
                            key={section.id}
                            id={section.id}
                            className={styles.legalSection}
                        >
                            <h2>{section.title}</h2>
                            {section.content}
                        </section>
                    ))}
                    <div className={styles.legalContact}>{closing}</div>
                </div>
            </div>
        </TitledPage>
    );
}
