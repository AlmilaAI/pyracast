import type { ReactNode } from "react";
import {
    calculatorHubPath,
    publicPath,
    type PublicPage,
} from "@/lib/public-metadata";
import { GuideDropdown, GuideMenu } from "./guide-menu";
import styles from "./guide.module.css";
import { plantFinderCopy } from "./plant-finder-copy";
import { SiteClose } from "./site-close";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

export type CalculatorTocItem = {
    readonly id: string;
    readonly title: string;
};

type CalculatorRelatedLink = {
    readonly href: string;
    readonly title: string;
    readonly description: string;
};

export type CalculatorRelatedSection = {
    readonly id: string;
    readonly title: string;
    readonly intro?: string;
    readonly items: readonly CalculatorRelatedLink[];
};

export function CalculatorPage({
    page = "guide",
    currentPath,
    structuredData,
    toc,
    title,
    titleAccent,
    meta,
    lead,
    instrument,
    sections,
    related,
}: {
    page?: PublicPage | "guide";
    currentPath: string;
    structuredData: object;
    toc: readonly CalculatorTocItem[];
    title: ReactNode;
    titleAccent?: ReactNode;
    meta: ReactNode;
    lead: ReactNode;
    instrument: ReactNode;
    sections: ReactNode;
    related?: CalculatorRelatedSection;
}) {
    const tocItems = toc.map(({ id, title: label }) => ({ id, title: label }));
    return (
        <>
            <link
                rel="preload"
                href="/solar/dm.woff2"
                as="font"
                type="font/woff2"
                crossOrigin="anonymous"
            />
            {titleAccent && (
                <link
                    rel="preload"
                    href="/solar/nr.woff2"
                    as="font"
                    type="font/woff2"
                    crossOrigin="anonymous"
                />
            )}
            <StructuredData data={structuredData} />
            <SiteShell
                language="tr"
                page={page}
                currentPath={currentPath}
                languageHref={`${publicPath("en", "home")}?language=en`}
                adaptiveSurface={false}
            >
                <main
                    id="main-content"
                    tabIndex={-1}
                    className={styles.page}
                    data-instrument-page=""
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
                    <nav className={styles.bar} aria-label="Sayfa menüsü">
                        <a href={calculatorHubPath}>← Hesaplayıcılar</a>
                        <GuideDropdown label="İçindekiler" items={tocItems} />
                    </nav>

                    <div className={styles.lead}>
                        <header>
                            <h1>
                                {title}
                                {titleAccent && (
                                    <>
                                        {" "}
                                        <em>{titleAccent}</em>
                                    </>
                                )}
                            </h1>
                            <div className={styles.date}>{meta}</div>
                            {lead}
                        </header>
                        {instrument}
                    </div>

                    <div className={styles.reading}>
                        <nav
                            aria-label="İçindekiler"
                            className={styles.contents}
                        >
                            <strong>İçindekiler</strong>
                            <GuideMenu items={tocItems} />
                        </nav>
                        <article>
                            {sections}
                            {related && (
                                <section id={related.id}>
                                    <h2>{related.title}</h2>
                                    {related.intro && <p>{related.intro}</p>}
                                    <ul className={styles.related}>
                                        {related.items.map(
                                            ({
                                                href,
                                                title: label,
                                                description,
                                            }) => (
                                                <li key={href}>
                                                    <a href={href}>
                                                        <strong>{label}</strong>
                                                        <span>
                                                            {description}
                                                        </span>
                                                        <b aria-hidden="true">
                                                            →
                                                        </b>
                                                    </a>
                                                </li>
                                            ),
                                        )}
                                    </ul>
                                </section>
                            )}
                        </article>
                    </div>
                    <SiteClose tr copy={plantFinderCopy.tr} />
                </main>
            </SiteShell>
        </>
    );
}
