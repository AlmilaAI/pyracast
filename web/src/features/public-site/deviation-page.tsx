import type { Language } from "@/i18n/language";
import { deviationPath, deviationTitle } from "@/lib/deviation-metadata";
import { plantDay, shiftDay } from "@/lib/format/time";
import { SiteShell } from "./site-shell";
import { labels } from "./instruments/deviation/copy";
import { Desk } from "./instruments/deviation/desk";
import styles from "./instruments/deviation/page.module.css";

export function DeviationPage({ language }: { language: Language }) {
    const current = plantDay("Europe/Istanbul").slice(0, 7);
    const previous = shiftDay(current + "-01", -1).slice(0, 7);
    return (
        <SiteShell
            language={language}
            currentPath={deviationPath[language]}
            page="guide"
            includeMotion={false}
        >
            <main className={styles.page} id="main-content" tabIndex={-1}>
                <h1>{deviationTitle[language]}</h1>
                <p>{labels(language).scope}</p>
                <Desk
                    language={language}
                    current={current}
                    initial={previous}
                />
            </main>
        </SiteShell>
    );
}
