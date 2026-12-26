import type { ReactNode } from "react";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { tryRequestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import {
    marketPages,
    publicPath,
    type PublicPage,
} from "@/lib/public-metadata";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { routes } from "@/lib/routes";
import { Brand } from "@/ui/brand";
import { ContactEmail } from "@/ui/contact-email";
import { LanguageLink } from "./language-link";
import styles from "./public-site.module.css";

export function SiteShell({
    language,
    page = "home",
    languageHref,
    adaptiveSurface = false,
    children,
}: {
    language: PublicLanguage;
    page?: PublicPage | "guide";
    languageHref?: string;
    adaptiveSurface?: boolean;
    children: ReactNode;
}) {
    const copy = homeCopy[language];
    const other = language === "en" ? "tr" : "en";
    const home = publicPath(language, "home");
    const bundle = language === "tr" ? tryRequestBundle() : null;
    const day = bundle ? plantDay("Europe/Istanbul") : "";
    const articles = bundle?.articles ?? [];
    const guides =
        language === "tr"
            ? [
                  {
                      path: marketPages.guideIndex.path,
                      title: marketPages.guideIndex.title,
                  },
                  ...articles.map(({ meta }) => ({
                      path: meta.path,
                      title: bundle
                          ? withFigures(
                                meta.title,
                                bundle.ruleData,
                                day,
                                articleLocalData(meta),
                            )
                          : meta.title,
                  })),
                  {
                      path: marketPages.kupstCalculator.path,
                      title: marketPages.kupstCalculator.title,
                  },
              ]
            : [];
    const switchHref =
        languageHref ??
        `${publicPath(other, page === "guide" ? "home" : page)}?language=${other}`;
    const isAdaptive =
        adaptiveSurface ||
        page === "guide" ||
        page === "guideIndex" ||
        page === "kupstCalculator";

    return (
        <div
            className={styles.site}
            data-page={page}
            data-surface={isAdaptive ? "adaptive" : undefined}
        >
            <a className={styles.skipLink} href="#main-content">
                {copy.skip}
            </a>
            <header className={styles.header}>
                <div className={styles.headerInner}>
                    <a className={styles.brand} href={home}>
                        <Brand surface="light" />
                    </a>
                    <div className={styles.headerActions}>
                        <LanguageLink
                            className={styles.language}
                            href={switchHref}
                            language={other}
                        >
                            {other === "tr" ? "Türkçe" : "English"}
                        </LanguageLink>
                        <a
                            className={styles.login}
                            href={routes.signIn(language)}
                        >
                            {copy.login}
                            <span aria-hidden="true"> ↗</span>
                        </a>
                    </div>
                </div>
            </header>
            {children}
            <footer className={styles.footer}>
                <div className={styles.footerInner}>
                    <div>
                        <a className={styles.footerBrand} href={home}>
                            <Brand surface="light" />
                        </a>
                        <p>{copy.footer}</p>
                    </div>
                    {guides.length > 0 && (
                        <nav aria-label="Rehber ve hesaplama">
                            {guides.map(({ path, title }) => (
                                <a key={path} href={path}>
                                    {title}
                                </a>
                            ))}
                        </nav>
                    )}
                    <nav
                        aria-label={
                            language === "en"
                                ? "Legal and contact"
                                : "Yasal bilgiler ve iletişim"
                        }
                    >
                        <a href={publicPath(language, "terms")}>{copy.terms}</a>
                        <a href={publicPath(language, "privacy")}>
                            {copy.privacy}
                        </a>
                        <a href={publicPath(language, "data-processing")}>
                            {copy.dataProcessing}
                        </a>
                        <a href={publicPath(language, "contact")}>
                            {copy.contact}
                        </a>
                        <ContactEmail />
                    </nav>
                </div>
            </footer>
        </div>
    );
}
