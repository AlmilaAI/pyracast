import type { Language } from "@/i18n/language";
import { legalCopy } from "@/features/public-site/legal-copy";
import { SiteShell } from "@/features/public-site/site-shell";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { publicPath } from "@/lib/public-metadata";
import { proofRequestCopy } from "./proof-request-copy";
import { ProofRequestForm } from "./proof-request-form";
import styles from "./proof-request.module.css";

export function ProofRequestPage({ language }: { language: Language }) {
    const copy = proofRequestCopy[language];
    const other: Language = language === "tr" ? "en" : "tr";
    const noticeVersion = legalCopy(language, "privacy").updated;

    return (
        <SiteShell
            language={language}
            page="proof-request"
            currentPath={proofRequestPath(language)}
            languageHref={`${proofRequestPath(other)}?language=${other}`}
        >
            <main id="main-content" tabIndex={-1} className={styles.main}>
                <a className={styles.back} href={publicPath(language, "home")}>
                    <span aria-hidden="true">← </span>
                    {copy.backHome}
                </a>
                <header className={styles.header}>
                    <p className={styles.eyebrow}>{copy.eyebrow}</p>
                    <h1>{copy.title}</h1>
                    <p className={styles.intro}>{copy.intro}</p>
                    <div className={styles.timing}>
                        <p>{copy.timing}</p>
                        {copy.languageNote && <p>{copy.languageNote}</p>}
                    </div>
                </header>
                <section
                    className={styles.card}
                    aria-label={copy.title}
                    data-proof-notice-version={noticeVersion}
                >
                    <ProofRequestForm
                        language={language}
                        noticeVersion={noticeVersion}
                    />
                </section>
            </main>
        </SiteShell>
    );
}
