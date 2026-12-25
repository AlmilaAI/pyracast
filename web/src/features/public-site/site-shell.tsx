import type { ReactNode } from "react";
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
    children,
}: {
    language: PublicLanguage;
    page?: PublicPage;
    children: ReactNode;
}) {
    const copy = homeCopy[language];
    const other = language === "en" ? "tr" : "en";
    const home = publicPath(language, "home");
    const guides = Object.values(marketPages).filter(
        (guide) => guide.language === language,
    );
    return (
        <div className={styles.site} data-page={page}>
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
                            href={`${publicPath(other, page)}?language=${other}`}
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
                        <a href={publicPath(language, "privacy")}>
                            {copy.privacy}
                        </a>
                        <a href={publicPath(language, "terms")}>{copy.terms}</a>
                        <ContactEmail />
                    </nav>
                </div>
            </footer>
        </div>
    );
}
