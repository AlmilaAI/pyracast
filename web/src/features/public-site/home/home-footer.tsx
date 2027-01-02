import type { Language } from "@/i18n/language";
import { kupstPath } from "@/lib/content/paths";
import { eu15Path } from "@/lib/eu15-metadata";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import {
    calculatorHubPath,
    guideListPath,
    marketPages,
    publicPath,
} from "@/lib/public-metadata";
import { timestampAlignmentPath } from "@/lib/timestamp-alignment-metadata";
import { trialPaths } from "@/lib/trial-metadata";
import { Brand } from "@/ui/brand";
import { ContactEmail } from "@/ui/contact-email";
import { homeCopy } from "../home-copy";
import { operatorDetails } from "../legal-copy";
import { SignUpLink } from "./chosen-plant";
import { SectionLinks, type HomeSections } from "./home-header";
import styles from "./home.module.css";
import { Icon } from "./icon";

export function HomeFooter({
    language,
    sections,
    methodPath,
    kupstGuide,
}: {
    language: Language;
    sections: HomeSections;
    methodPath: string | null;
    kupstGuide: boolean;
}) {
    const tr = language === "tr";
    const copy = homeCopy[language];
    const { title, terms, compare } = copy.home.footer;
    const { phone, email } = operatorDetails;
    return (
        <footer id="contact" className={styles.footer}>
            <div className={styles.section}>
                <div className={styles.split}>
                    <div>
                        <h2>{title}</h2>
                        <p>{terms}</p>
                        <div className={styles.start}>
                            <SignUpLink
                                language={language}
                                className={styles.button}
                            >
                                {copy.home.plants.actions.signUp}
                                <Icon name="arrow" />
                            </SignUpLink>
                            <a href={trialPaths[language]}>{compare}</a>
                        </div>
                    </div>
                    <div className={styles.direct}>
                        <h3>{copy.contact}</h3>
                        <ContactEmail label={email} />
                        {phone && (
                            <a href={`tel:${phone.replaceAll(" ", "")}`}>
                                {phone}
                            </a>
                        )}
                    </div>
                </div>
                <nav
                    className={styles.resources}
                    aria-label={tr ? "Kaynaklar" : "Resources"}
                >
                    {methodPath && (
                        <a href={methodPath}>
                            {tr ? "Nasıl ölçüyoruz" : "How we measure"}
                        </a>
                    )}
                    {tr ? (
                        <>
                            <a href={calculatorHubPath}>Hesaplayıcılar</a>
                            <a href={guideListPath}>Rehberler</a>
                            <a href={forecastFilePath}>Tahmin dosyası</a>
                            {kupstGuide && <a href={kupstPath}>KÜPST</a>}
                            <a href={marketPages.outageCalculator.path}>
                                Arıza
                            </a>
                        </>
                    ) : (
                        <>
                            <a href={eu15Path}>EU 15-min</a>
                            <a href={timestampAlignmentPath}>
                                Timestamp alignment
                            </a>
                        </>
                    )}
                    <a href={publicPath(language, "data-sources")}>
                        {copy.dataSources}
                    </a>
                    <a href={publicPath(language, "contact")}>{copy.contact}</a>
                </nav>
                <div className={styles.foot}>
                    <a
                        className={styles.brand}
                        href={publicPath(language, "home")}
                    >
                        <Brand surface="light" />
                    </a>
                    <nav aria-label={tr ? "Alt menü" : "Footer"}>
                        <SectionLinks language={language} sections={sections} />
                    </nav>
                    <div>
                        <a href={publicPath(language, "terms")}>{copy.terms}</a>
                        <a href={publicPath(language, "privacy")}>
                            {copy.privacy}
                        </a>
                        <a href={publicPath(language, "data-processing")}>
                            {copy.dataProcessing}
                        </a>
                    </div>
                </div>
            </div>
        </footer>
    );
}
