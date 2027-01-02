import { deviationPath } from "@/lib/deviation-metadata";
import { tryRequestBundle } from "@/lib/content/request";
import { eu15Path } from "@/lib/eu15-metadata";
import { kgupAccuracyPath } from "@/lib/kgup-accuracy-metadata";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import {
    calculatorHubPath,
    guideListPath,
    publicPages,
    publicPath,
    type PublicPage,
} from "@/lib/public-metadata";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { routes } from "@/lib/routes";
import { signUpPath } from "@/lib/sign-up-path";
import { timestampAlignmentPath } from "@/lib/timestamp-alignment-metadata";
import { Brand } from "@/ui/brand";
import { ContactEmail } from "@/ui/contact-email";
import { headers } from "next/headers";
import type { ReactNode } from "react";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { LanguageLink } from "./language-link";
import styles from "./public-site.module.css";
import { MobileMenu, SiteFrame } from "./site-frame";

const translatedPages = new Set<string>(publicPages);

// Translated pages that ship outside publicPages.
const pairedPaths = {
    "proof-request": proofRequestPath,
    "kgup-accuracy": kgupAccuracyPath,
} as const;
type PairedPage = keyof typeof pairedPaths;
type ShellPage = PublicPage | PairedPage | "guide" | "notFound";

function isPairedPage(page: ShellPage): page is PairedPage {
    return page in pairedPaths;
}

function languageSwitch(
    language: PublicLanguage,
    page: ShellPage,
    currentPath: string | undefined,
    languageHref: string | undefined,
    hasTrMethod: boolean,
): { href: string; label: string; target: PublicLanguage } {
    const target: PublicLanguage = language === "en" ? "tr" : "en";
    if (isPairedPage(page)) {
        return {
            href: `${pairedPaths[page](target)}?language=${target}`,
            label: target === "tr" ? "Türkçe" : "English",
            target,
        };
    }
    if (currentPath === deviationPath[language])
        return {
            href: deviationPath[language] + "?language=" + target,
            label: target === "tr" ? "Türkçe" : "English",
            target,
        };
    if (currentPath === methodologyPath && hasTrMethod) {
        return {
            href: `${methodologyPath}?language=tr`,
            label: "Türkçe",
            target,
        };
    }
    if (currentPath === turkishMethodologyPath) {
        return {
            href: `${methodologyPath}?language=en`,
            label: "English",
            target,
        };
    }
    if (languageHref) {
        return {
            href: languageHref,
            label: target === "tr" ? "Türkçe" : "English",
            target,
        };
    }
    if (translatedPages.has(page)) {
        return {
            href: `${publicPath(target, page as PublicPage)}?language=${target}`,
            label: target === "tr" ? "Türkçe" : "English",
            target,
        };
    }
    return {
        href: `${publicPath(target, "home")}?language=${target}`,
        label: target === "tr" ? "Türkçe ana sayfa" : "English homepage",
        target,
    };
}

export async function SiteShell({
    language,
    page,
    currentPath,
    languageHref,
    adaptiveSurface = page === "guide" || page === "guideIndex",
    includeMotion = true,
    children,
}: {
    language: PublicLanguage;
    page: ShellPage;
    currentPath?: string;
    languageHref?: string;
    adaptiveSurface?: boolean;
    includeMotion?: boolean;
    children: ReactNode;
}) {
    const nonce = includeMotion
        ? ((await headers()).get("x-nonce") ?? undefined)
        : undefined;
    const hasTrMethod = hasTurkishMethodologyGuide(await tryRequestBundle());
    const copy = homeCopy[language];
    const {
        href: switchHref,
        label: otherLabel,
        target: other,
    } = languageSwitch(language, page, currentPath, languageHref, hasTrMethod);
    const home = publicPath(language, "home");
    const activePath =
        currentPath ??
        (page !== "guide" && page !== "notFound" && !isPairedPage(page)
            ? publicPath(language, page)
            : undefined);
    const currentFor = (href: string) =>
        activePath === href ? ("page" as const) : undefined;
    const calculatorCurrent =
        activePath === calculatorHubPath
            ? ("page" as const)
            : activePath?.startsWith(calculatorHubPath)
              ? ("true" as const)
              : undefined;
    const contactHref = publicPath(language, "contact");
    const signInHref = routes.signIn(language);
    const trialHref = signUpPath(language);
    const navLabel = language === "tr" ? "Ana menü" : "Primary";

    const links = (
        <>
            <a href={home + "#how"}>{copy.how}</a>
            {language === "tr" ? (
                <>
                    {hasTrMethod && (
                        <a
                            href={turkishMethodologyPath}
                            aria-current={currentFor(turkishMethodologyPath)}
                        >
                            Nasıl ölçüyoruz
                        </a>
                    )}
                    <a
                        href={calculatorHubPath}
                        aria-current={calculatorCurrent}
                    >
                        Hesaplayıcılar
                    </a>
                    <a
                        href={guideListPath}
                        aria-current={currentFor(guideListPath)}
                    >
                        Rehberler
                    </a>
                </>
            ) : (
                <>
                    <a
                        href={methodologyPath}
                        aria-current={currentFor(methodologyPath)}
                    >
                        How we measure
                    </a>
                    <a href={eu15Path} aria-current={currentFor(eu15Path)}>
                        EU 15-min
                    </a>
                </>
            )}
            <a href={contactHref} aria-current={currentFor(contactHref)}>
                {copy.contact}
            </a>
        </>
    );

    return (
        <SiteFrame
            language={language}
            page={page}
            className={styles.site}
            skipClassName={styles.skip}
            adaptive={adaptiveSurface}
            motion={includeMotion}
            header={
                <header className={styles.hdr}>
                    <div className={styles.bar}>
                        <a className={styles.brand} href={home}>
                            <Brand surface="light" />
                        </a>
                        <nav className={styles.nav} aria-label={navLabel}>
                            {links}
                        </nav>
                        <div className={styles.act}>
                            <LanguageLink
                                className={`${styles.lang} ${styles.deskAct}`}
                                href={switchHref}
                                language={other}
                            >
                                {otherLabel}
                            </LanguageLink>
                            <a
                                className={`${styles.login} ${styles.deskAct}`}
                                href={signInHref}
                            >
                                {copy.login}
                            </a>
                            <a className={styles.trial} href={trialHref}>
                                {copy.trial}
                            </a>
                            <MobileMenu
                                language={language}
                                className={styles.mob}
                                script={includeMotion ? { nonce } : null}
                            >
                                <div
                                    className={styles.mobTop}
                                    data-mobile-top=""
                                >
                                    <LanguageLink
                                        className={styles.lang}
                                        href={switchHref}
                                        language={other}
                                    >
                                        {otherLabel}
                                    </LanguageLink>
                                    <a
                                        className={styles.login}
                                        href={signInHref}
                                    >
                                        {copy.login}
                                    </a>
                                </div>
                                {links}
                            </MobileMenu>
                        </div>
                    </div>
                </header>
            }
            footer={
                <footer className={styles.ftr}>
                    <div className={styles.foot}>
                        <div>
                            <a className={styles.brand} href={home}>
                                <Brand surface="light" />
                            </a>
                        </div>
                        <nav
                            aria-label={
                                language === "en" ? "Footer" : "Alt menü"
                            }
                        >
                            {language === "tr" ? (
                                <>
                                    {hasTrMethod && (
                                        <a
                                            href={turkishMethodologyPath}
                                            aria-current={currentFor(
                                                turkishMethodologyPath,
                                            )}
                                        >
                                            Nasıl ölçüyoruz
                                        </a>
                                    )}
                                    <a
                                        href={calculatorHubPath}
                                        aria-current={currentFor(
                                            calculatorHubPath,
                                        )}
                                    >
                                        Hesaplayıcılar
                                    </a>
                                    <a
                                        href={guideListPath}
                                        aria-current={currentFor(guideListPath)}
                                    >
                                        Rehberler
                                    </a>
                                </>
                            ) : (
                                <>
                                    <a
                                        href={methodologyPath}
                                        aria-current={currentFor(
                                            methodologyPath,
                                        )}
                                    >
                                        How we measure
                                    </a>
                                    <a
                                        href={eu15Path}
                                        aria-current={currentFor(eu15Path)}
                                    >
                                        EU 15-min
                                    </a>
                                    <a
                                        href={timestampAlignmentPath}
                                        aria-current={currentFor(
                                            timestampAlignmentPath,
                                        )}
                                    >
                                        Timestamp alignment
                                    </a>
                                </>
                            )}
                            <a
                                href={publicPath(language, "terms")}
                                aria-current={currentFor(
                                    publicPath(language, "terms"),
                                )}
                            >
                                {copy.terms}
                            </a>
                            <a
                                href={publicPath(language, "privacy")}
                                aria-current={currentFor(
                                    publicPath(language, "privacy"),
                                )}
                            >
                                {copy.privacy}
                            </a>
                            <a
                                href={publicPath(language, "data-processing")}
                                aria-current={currentFor(
                                    publicPath(language, "data-processing"),
                                )}
                            >
                                {copy.dataProcessing}
                            </a>
                            <a
                                href={publicPath(language, "data-sources")}
                                aria-current={currentFor(
                                    publicPath(language, "data-sources"),
                                )}
                            >
                                {copy.dataSources}
                            </a>
                            <a
                                href={contactHref}
                                aria-current={currentFor(contactHref)}
                            >
                                {copy.contact}
                            </a>
                            <ContactEmail />
                        </nav>
                    </div>
                </footer>
            }
        >
            {children}
        </SiteFrame>
    );
}
