import { kupstPath } from "@/lib/content/paths";
import { tryRequestBundle } from "@/lib/content/request";
import { eu15Path } from "@/lib/eu15-metadata";
import type { ReactNode } from "react";
import { signUpPath } from "@/lib/sign-up-path";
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
    currentPath,
    languageHref,
    adaptiveSurface = page === "guide" || page === "guideIndex",
    includeMotion = true,
    children,
}: {
    language: PublicLanguage;
    page?: PublicPage | "guide";
    currentPath?: string;
    languageHref?: string;
    adaptiveSurface?: boolean;
    includeMotion?: boolean;
    children: ReactNode;
}) {
    const copy = homeCopy[language];
    const other = language === "en" ? "tr" : "en";
    const home = publicPath(language, "home");
    const activePath =
        currentPath ??
        (page !== "guide" ? publicPath(language, page) : undefined);
    const currentFor = (href: string) =>
        activePath === href ? ("page" as const) : undefined;
    const contactHref = publicPath(language, "contact");
    const links = (
        <>
            <a href={home + "#how"}>{copy.how}</a>
            {language === "en" && (
                <a href={eu15Path} aria-current={currentFor(eu15Path)}>
                    EU 15-min
                </a>
            )}
            {language === "tr" && (
                <>
                    <a
                        href={marketPages.guideIndex.path}
                        aria-current={currentFor(marketPages.guideIndex.path)}
                    >
                        Rehberler
                    </a>
                    {tryRequestBundle()?.articles.some(
                        ({ meta }) => meta.path === kupstPath,
                    ) && (
                        <a
                            href={kupstPath}
                            aria-current={currentFor(kupstPath)}
                        >
                            KÜPST hesapla
                        </a>
                    )}
                </>
            )}
            <a href={contactHref} aria-current={currentFor(contactHref)}>
                {copy.contact}
            </a>
        </>
    );
    const trial = (
        <a className={styles.trial} href={signUpPath(language)}>
            {copy.trial}
        </a>
    );
    const switchHref =
        languageHref ??
        `${publicPath(other, page === "guide" ? "home" : page)}?language=${other}`;

    return (
        <div
            className={styles.site}
            data-page={page}
            data-surface={adaptiveSurface ? "adaptive" : undefined}
        >
            {includeMotion && (
                <link
                    rel="stylesheet"
                    href={
                        "/solar/motion.css?v=" +
                        (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                    }
                    precedence="default"
                />
            )}
            <a className={styles.skipLink} href="#main-content">
                {copy.skip}
            </a>
            <header className={styles.header}>
                <div className={styles.headerInner}>
                    <a className={styles.brand} href={home}>
                        <Brand surface="light" />
                    </a>
                    <nav className={styles.desktop}>{links}</nav>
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
                        </a>
                        <div className={styles.desktop}>{trial}</div>
                        <details className={styles.mobile} data-mobile-menu="">
                            <summary
                                aria-label={language === "tr" ? "Menü" : "Menu"}
                            >
                                <svg
                                    width="24"
                                    height="24"
                                    viewBox="0 0 24 24"
                                    aria-hidden="true"
                                >
                                    <line
                                        data-menu-bar="top"
                                        x1="2"
                                        y1="8"
                                        x2="22"
                                        y2="8"
                                        stroke="currentColor"
                                        strokeWidth="2"
                                        strokeLinecap="round"
                                    />
                                    <line
                                        data-menu-bar="bottom"
                                        x1="2"
                                        y1="16"
                                        x2="22"
                                        y2="16"
                                        stroke="currentColor"
                                        strokeWidth="2"
                                        strokeLinecap="round"
                                    />
                                </svg>
                            </summary>
                            <nav>
                                {links}
                                {trial}
                            </nav>
                        </details>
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
                    </div>
                    <nav
                        aria-label={
                            language === "en"
                                ? "Legal and contact"
                                : "Yasal bilgiler ve iletişim"
                        }
                    >
                        {language === "tr" && (
                            <a href={marketPages.guideIndex.path}>
                                {marketPages.guideIndex.title}
                            </a>
                        )}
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
