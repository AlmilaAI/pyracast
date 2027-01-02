import type { Language } from "@/i18n/language";
import {
    calculatorHubPath,
    guideListPath,
    publicPath,
} from "@/lib/public-metadata";
import { eu15Path } from "@/lib/eu15-metadata";
import { routes } from "@/lib/routes";
import { Brand } from "@/ui/brand";
import { homeCopy } from "../home-copy";
import { LanguageLink } from "../language-link";
import { MobileMenu } from "../site-frame";
import { SignUpLink } from "./chosen-plant";
import styles from "./home.module.css";

/** Sections that are on the page only with their figures or rules. */
export type HomeSections = { comparison: boolean; cost: boolean };

export function SectionLinks({
    language,
    sections,
}: {
    language: Language;
    sections: HomeSections;
}) {
    const { nav } = homeCopy[language].home;
    return (
        <>
            {sections.comparison && <a href="#comparison">{nav.comparison}</a>}
            <a href="#how">{nav.forecast}</a>
            {sections.cost && <a href="#hour-cost">{nav.cost}</a>}
        </>
    );
}

export function HomeHeader({
    language,
    sections,
    methodPath,
    nonce,
}: {
    language: Language;
    sections: HomeSections;
    methodPath: string | null;
    nonce: string | undefined;
}) {
    const tr = language === "tr";
    const other = tr ? "en" : "tr";
    const copy = homeCopy[language];
    const label = tr ? "Ana menü" : "Primary";
    const links = (
        <>
            <SectionLinks language={language} sections={sections} />
            <a href="#contact">{copy.home.nav.contact}</a>
        </>
    );
    return (
        <header className={styles.header}>
            <div className={styles.bar}>
                <a className={styles.brand} href={publicPath(language, "home")}>
                    <Brand surface="light" />
                </a>
                <nav aria-label={label}>{links}</nav>
                <div className={styles.tools}>
                    <LanguageLink
                        href={`${publicPath(other, "home")}?language=${other}`}
                        language={other}
                        label={tr ? "EN, English" : "TR, Türkçe"}
                    >
                        {other.toUpperCase()}
                    </LanguageLink>
                    <a className={styles.login} href={routes.signIn(language)}>
                        {copy.login}
                    </a>
                    <MobileMenu
                        language={language}
                        className={styles.menu}
                        script={{ nonce }}
                    >
                        {links}
                        {methodPath && (
                            <a href={methodPath}>
                                {tr ? "Nasıl ölçüyoruz" : "How we measure"}
                            </a>
                        )}
                        {tr ? (
                            <>
                                <a href={calculatorHubPath}>Hesaplayıcılar</a>
                                <a href={guideListPath}>Rehberler</a>
                            </>
                        ) : (
                            <a href={eu15Path}>EU 15-min</a>
                        )}
                        <SignUpLink language={language}>
                            {copy.trial}
                        </SignUpLink>
                    </MobileMenu>
                </div>
            </div>
        </header>
    );
}
