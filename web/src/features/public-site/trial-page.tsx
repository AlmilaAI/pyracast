import { tryRequestBundle } from "@/lib/content/request";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import { publicPath } from "@/lib/public-metadata";
import {
    trialOtherLanguage,
    trialPaths,
    trialPreviews,
    trialSamples,
} from "@/lib/trial-metadata";
import enCopy from "./trial-copy.en.json";
import trCopy from "./trial-copy.tr.json";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { SiteShell } from "./site-shell";
import shellStyles from "./public-site.module.css";
import styles from "./trial-page.module.css";

type TrialCopy = typeof enCopy;

const COPY: Record<PublicLanguage, TrialCopy> = {
    en: enCopy,
    tr: trCopy,
};

export async function TrialPage({ language }: { language: PublicLanguage }) {
    const bundle = language === "tr" ? await tryRequestBundle() : null;
    const hasTrGuide = language === "tr" && hasTurkishMethodologyGuide(bundle);
    const other = trialOtherLanguage(language);
    const shell = homeCopy[language];
    const t = COPY[language];
    const preview = trialPreviews[language];
    const guideHref = hasTrGuide ? turkishMethodologyPath : methodologyPath;
    const guideLabel = hasTrGuide ? t.guideTrLabel : t.guideFallbackLabel;

    return (
        <SiteShell
            language={language}
            page="guide"
            currentPath={trialPaths[language]}
            languageHref={`${trialPaths[other]}?language=${other}`}
            adaptiveSurface={false}
        >
            <main
                id="main-content"
                className={shellStyles.legalMain}
                tabIndex={-1}
            >
                <a
                    className={shellStyles.backLink}
                    href={publicPath(language, "home")}
                >
                    <span aria-hidden="true">← </span>
                    {shell.back}
                </a>

                <header className={shellStyles.legalHeader}>
                    <p className={shellStyles.eyebrow}>Pyracast</p>
                    <h1>{t.title}</h1>
                    <div className={shellStyles.legalIntro}>
                        <p>{t.intro}</p>
                    </div>
                </header>

                <div className={styles.actionRow}>
                    <a
                        className={styles.downloadButton}
                        href={trialSamples[language]}
                        download
                    >
                        {t.downloadLabel}
                    </a>
                </div>

                <ol className={styles.steps}>
                    <li>{t.step1}</li>
                    <li>{t.step2}</li>
                    <li>
                        {t.step3Prefix}
                        <a href={publicPath(language, "contact")}>
                            {t.step3Link}
                        </a>
                        {t.step3Suffix}
                    </li>
                </ol>

                <p className={styles.fairness}>{t.fairness}</p>

                <p className={styles.guideLink}>
                    <a href={guideHref}>{guideLabel}</a>
                </p>

                <figure className={styles.preview}>
                    <picture>
                        <img
                            src={preview.src}
                            width={preview.width}
                            height={preview.height}
                            alt={t.previewAlt}
                            decoding="async"
                        />
                    </picture>
                    <figcaption>{t.previewCaption}</figcaption>
                </figure>
            </main>
        </SiteShell>
    );
}
