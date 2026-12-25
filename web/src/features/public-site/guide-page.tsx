import { GuideBlocks, type Block } from "./guide-blocks";
import { CheckedOn } from "./checked-on";
import {
    marketPages,
    publicPath,
    type MarketPage,
} from "@/lib/public-metadata";
import { GuideMenu } from "./guide-menu";
import { SiteShell } from "./site-shell";
import styles from "./guide.module.css";

type Section = { id: string; title: string; blocks: Block[] };

export function GuidePage({
    page,
    day,
    answer,
    exercise,
    sections,
    closing,
    next,
}: {
    page: MarketPage;
    day: string;
    answer: Block[];
    exercise: Section;
    sections: Section[];
    closing: Block[];
    next: { question: string; href: string };
}) {
    const contents = (
        <GuideMenu
            items={[exercise, ...sections].map(({ id, title }) => ({
                id,
                title,
            }))}
        />
    );
    return (
        <SiteShell language="tr" page={page}>
            <main id="main-content" tabIndex={-1} className={styles.page}>
                <nav className={styles.bar} aria-label="Rehber menüsü">
                    <a href={publicPath("tr", "guideIndex")}>← Tüm rehberler</a>
                    <details>
                        <summary>İçindekiler</summary>
                        {contents}
                    </details>
                    <span>
                        <CheckedOn />
                    </span>
                </nav>
                <div className={styles.lead}>
                    <header>
                        <h1>{marketPages[page].title}</h1>
                        <GuideBlocks day={day} blocks={answer} />
                    </header>
                    <section id={exercise.id}>
                        <GuideBlocks day={day} blocks={exercise.blocks} />
                    </section>
                </div>
                <p className={styles.date}>
                    <CheckedOn />
                </p>
                <div className={styles.reading}>
                    <nav aria-label="İçindekiler" className={styles.contents}>
                        <strong>İçindekiler</strong>
                        {contents}
                    </nav>
                    <article>
                        {sections.map(({ id, title, blocks }) => (
                            <section key={id} id={id}>
                                <h2>{title}</h2>
                                <GuideBlocks day={day} blocks={blocks} />
                            </section>
                        ))}
                        <div className={styles.end}>
                            <GuideBlocks day={day} blocks={closing} />
                            <a href={next.href}>{next.question} →</a>
                        </div>
                    </article>
                </div>
            </main>
        </SiteShell>
    );
}
