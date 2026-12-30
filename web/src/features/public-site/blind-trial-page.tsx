import {
    blindTrialOtherLanguage,
    blindTrialPaths,
    blindTrialSamples,
    blindTrialUpdated,
} from "@/lib/blind-trial-metadata";
import { tryRequestBundle } from "@/lib/content/request";
import { formatClockMinutes, formatDay, plantDay } from "@/lib/format/time";
import { gateRuleIds, ruleOn, type MarketRule } from "@/lib/market-rules";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import { publicPath } from "@/lib/public-metadata";
import enCopy from "./blind-trial-copy.en.json";
import trCopy from "./blind-trial-copy.tr.json";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { SiteShell } from "./site-shell";
import shellStyles from "./public-site.module.css";
import styles from "./blind-trial.module.css";

const EPIAS_OFFERS_URL =
    "https://www.epias.com.tr/gun-oncesi-piyasasi/surecler/";
const EPIAS_PLANS_URL = "https://www.epias.com.tr/dgp-sureci/";
const USNO_SUN_URL = "https://aa.usno.navy.mil/data/RS_OneYear";
const IEA_TASK36_URL =
    "https://iea-wind.org/wp-content/uploads/2022/06/IEAWind_Task36_Recommended_Practice_Part2_2nd_Edition_public.pdf#page=33";

type PageCopy = typeof enCopy;

const PAGE_COPY: Record<PublicLanguage, PageCopy> = {
    en: enCopy,
    tr: trCopy,
};

function clockRuleText(rule: MarketRule | undefined): string | null {
    if (!rule || rule.unit !== "clockMinutes") return null;
    return formatClockMinutes(rule.value);
}

function resolveGates(
    bundle: Awaited<ReturnType<typeof tryRequestBundle>>,
    today: string,
) {
    const rules = bundle?.ruleData.rules;
    const offersRule = rules
        ? ruleOn(rules, gateRuleIds.offers, today)
        : undefined;
    const planRule = rules ? ruleOn(rules, gateRuleIds.plan, today) : undefined;
    return {
        offersClock: clockRuleText(offersRule),
        planClock: clockRuleText(planRule),
        offersSourceUrl: offersRule?.source.url ?? EPIAS_OFFERS_URL,
        planSourceUrl: planRule?.source.url ?? EPIAS_PLANS_URL,
    };
}

function GateRow({
    name,
    gateKey,
    clock,
    tzSuffix,
    unavailableNotice,
    sourceUrl,
    sourceLabel,
}: {
    name: string;
    gateKey: "offers" | "plan";
    clock: string | null;
    tzSuffix: string;
    unavailableNotice: string;
    sourceUrl: string;
    sourceLabel: string;
}) {
    return (
        <div>
            <dt>{name}</dt>
            <dd>
                {clock ? (
                    <>
                        <strong data-gate={gateKey}>{`D−1 ${clock}`}</strong>
                        {tzSuffix}
                    </>
                ) : (
                    <span data-gate={`${gateKey}-unavailable`}>
                        {unavailableNotice}
                    </span>
                )}
                <a href={sourceUrl} rel="noopener noreferrer">
                    {sourceLabel}
                </a>
            </dd>
        </div>
    );
}

export async function BlindTrialPage({
    language,
}: {
    language: PublicLanguage;
}) {
    const bundle = await tryRequestBundle();
    const today = plantDay("Europe/Istanbul");
    const gates = resolveGates(bundle, today);
    const hasTrGuide = hasTurkishMethodologyGuide(bundle);
    const other = blindTrialOtherLanguage(language);
    const shell = homeCopy[language];
    const t = PAGE_COPY[language];

    const protocolHref = hasTrGuide
        ? `${turkishMethodologyPath}#kor-deneme`
        : methodologyPath;
    const outageHref = hasTrGuide
        ? `${turkishMethodologyPath}#duruslar-ve-sinirlar`
        : `${methodologyPath}#outage-separation`;
    const readinessHref = hasTrGuide
        ? `${turkishMethodologyPath}#saatler-ve-veriler`
        : `${methodologyPath}#cutoff-discipline`;

    const readinessLabel = hasTrGuide
        ? t.readinessLabelTrGuide
        : t.readinessLabelFallback;
    const outageLabel = hasTrGuide
        ? t.outageLabelTrGuide
        : t.outageLabelFallback;
    const protocolLabel = hasTrGuide
        ? t.protocolLabelTrGuide
        : t.protocolLabelFallback;

    return (
        <SiteShell
            language={language}
            page="guide"
            currentPath={blindTrialPaths[language]}
            languageHref={blindTrialPaths[other]}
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
                    <p className={shellStyles.updated}>
                        {shell.updated}:{" "}
                        <time dateTime={blindTrialUpdated}>
                            {formatDay(language, blindTrialUpdated)}
                        </time>
                    </p>
                </header>

                <aside className={styles.downloadCard} aria-label={t.cardAria}>
                    <h2>{t.cardHeading}</h2>
                    <p>{t.cardBody}</p>
                    <div className={styles.downloadActions}>
                        <a
                            className={styles.downloadButton}
                            href={blindTrialSamples[language]}
                            download
                        >
                            {t.downloadLabel}
                        </a>
                        <span className={styles.downloadMeta}>
                            {t.downloadMeta}
                        </span>
                    </div>
                </aside>

                <div className={shellStyles.legalLayoutSingle}>
                    <div className={shellStyles.legalBody}>
                        <section
                            id="setup"
                            className={shellStyles.legalSection}
                        >
                            <h2>{t.sec1Title}</h2>
                            <ul>
                                <li>
                                    <strong>{t.s1PointLead}</strong>{" "}
                                    {t.s1PointBody}
                                </li>
                                <li>
                                    <strong>{t.s1HistLead}</strong>{" "}
                                    {t.s1HistBody}
                                    <a href={readinessHref}>{readinessLabel}</a>
                                    .
                                </li>
                                <li>
                                    <strong>{t.s1SunLead}</strong>{" "}
                                    {t.s1SunBefore}
                                    <a
                                        href={USNO_SUN_URL}
                                        rel="noopener noreferrer"
                                    >
                                        {t.s1SunLink}
                                    </a>
                                    {t.s1SunAfter}
                                </li>
                                <li>
                                    <strong>{t.s1OutageLead}</strong>{" "}
                                    {t.s1OutageBody}
                                    <a href={outageHref}>{outageLabel}</a>
                                    {" · "}
                                    <a
                                        href={IEA_TASK36_URL}
                                        rel="noopener noreferrer"
                                    >
                                        IEA Wind Task 36, Part 2, Ch. 5
                                    </a>
                                    .
                                </li>
                            </ul>

                            <dl className={styles.gateList} data-trial-gates="">
                                <GateRow
                                    name={t.offersName}
                                    gateKey="offers"
                                    clock={gates.offersClock}
                                    tzSuffix={t.tzSuffix}
                                    unavailableNotice={t.unavailableNotice}
                                    sourceUrl={gates.offersSourceUrl}
                                    sourceLabel={t.offersSourceLabel}
                                />
                                <GateRow
                                    name={t.planName}
                                    gateKey="plan"
                                    clock={gates.planClock}
                                    tzSuffix={t.tzSuffix}
                                    unavailableNotice={t.unavailableNotice}
                                    sourceUrl={gates.planSourceUrl}
                                    sourceLabel={t.planSourceLabel}
                                />
                            </dl>
                            <p className={styles.gateNote}>{t.gateNote}</p>
                        </section>

                        <section
                            id="daily"
                            className={shellStyles.legalSection}
                        >
                            <h2>{t.sec2Title}</h2>
                            <ul>
                                <li>
                                    <strong>{t.s2FreezeLead}</strong>{" "}
                                    {t.s2FreezeBody}
                                </li>
                                <li>
                                    <strong>{t.s2ArchiveLead}</strong>{" "}
                                    {t.s2ArchiveBody}
                                </li>
                                <li>
                                    <strong>{t.s2BoundaryLead}</strong>{" "}
                                    {t.s2BoundaryBody}
                                </li>
                            </ul>
                        </section>

                        <section
                            id="result"
                            className={shellStyles.legalSection}
                        >
                            <h2>{t.sec3Title}</h2>
                            <ul>
                                <li>
                                    <strong>{t.s3DeliveryLead}</strong>{" "}
                                    {t.s3DeliveryBody}
                                </li>
                                <li>
                                    <strong>{t.s3MetricsLead}</strong>{" "}
                                    {t.s3MetricsBody}
                                </li>
                                <li>
                                    <strong>{t.s3WorstLead}</strong>{" "}
                                    {t.s3WorstBody}
                                </li>
                            </ul>

                            <div className={styles.linksRow}>
                                <a href={protocolHref}>{protocolLabel}</a>
                                {language === "en" && hasTrGuide && (
                                    <a href={methodologyPath}>
                                        How we measure forecasts (English)
                                    </a>
                                )}
                            </div>
                        </section>

                        <div className={shellStyles.legalContact}>
                            <p>
                                {t.closingPrefix}
                                <a href={publicPath(language, "contact")}>
                                    {shell.contact}
                                </a>
                                .
                            </p>
                        </div>
                    </div>
                </div>
            </main>
        </SiteShell>
    );
}
