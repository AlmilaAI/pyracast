import type { Metadata } from "next";
import { headers } from "next/headers";
import { NotFoundLink } from "@/features/public-site/not-found-link";
import { SiteShell } from "@/features/public-site/site-shell";
import styles from "@/features/public-site/public-site.module.css";
import { notFoundLocaleHeader } from "@/i18n/request-language";
import {
    calculatorHubPath,
    guideListPath,
    publicPath,
} from "@/lib/public-metadata";
import { routes } from "@/lib/routes";

async function isTurkishNotFound() {
    return (await headers()).get(notFoundLocaleHeader) === "tr";
}

export async function generateMetadata(): Promise<Metadata> {
    const trFirst = await isTurkishNotFound();
    return {
        title: {
            absolute: trFirst
                ? "Sayfa bulunamadı | Pyracast"
                : "Page not found | Pyracast",
        },
    };
}

// Omit motion.css here: Next.js serializes NotFound into every route's RSC payload, which would otherwise emit an unused preload on /app/.
export default async function NotFound() {
    const trFirst = await isTurkishNotFound();
    const enBody = (
        <>
            <p className={styles.legalIntro}>
                The address may be mistyped or the page may have moved.
            </p>
            <p className={styles.legalIntro}>
                <NotFoundLink
                    home={{
                        href: publicPath("en", "home"),
                        label: "Go to the homepage",
                    }}
                    app={{
                        href: routes.entry(),
                        label: "Go to the app",
                    }}
                />
            </p>
        </>
    );
    const trBody = (
        <>
            <p className={styles.legalIntro}>
                Adres yanlış yazılmış ya da sayfa taşınmış olabilir.
            </p>
            <p className={styles.legalIntro}>
                <NotFoundLink
                    home={{
                        href: publicPath("tr", "home"),
                        label: "Ana sayfaya git",
                    }}
                    app={{
                        href: routes.entry(),
                        label: "Uygulamaya git",
                    }}
                    secondary={[
                        {
                            href: calculatorHubPath,
                            label: "Hesaplayıcılar",
                        },
                        {
                            href: guideListPath,
                            label: "Rehberler",
                        },
                    ]}
                />
            </p>
        </>
    );

    return (
        <SiteShell
            language={trFirst ? "tr" : "en"}
            page="notFound"
            includeMotion={false}
        >
            <main id="main-content" className={styles.legalMain} tabIndex={-1}>
                {trFirst ? (
                    <>
                        <header className={styles.legalHeader} lang="tr">
                            <p className={styles.eyebrow}>404</p>
                            <h1>Sayfa bulunamadı</h1>
                            {trBody}
                        </header>
                        <section className={styles.legalHeader} lang="en">
                            <h2>Page not found</h2>
                            {enBody}
                        </section>
                    </>
                ) : (
                    <>
                        <header className={styles.legalHeader} lang="en">
                            <p className={styles.eyebrow}>404</p>
                            <h1>Page not found</h1>
                            {enBody}
                        </header>
                        <section className={styles.legalHeader} lang="tr">
                            <h2>Sayfa bulunamadı</h2>
                            {trBody}
                        </section>
                    </>
                )}
            </main>
        </SiteShell>
    );
}
