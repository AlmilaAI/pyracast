import { headers } from "next/headers";
import { clippingLabPath } from "@/lib/clipping-lab-metadata";
import { tryRequestBundle } from "@/lib/content/request";
import { kupstPath } from "@/lib/content/paths";
import { eu15Path } from "@/lib/eu15-metadata";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import { methodologyPath } from "@/lib/methodology-metadata";
import { marketPages } from "@/lib/public-metadata";
import { ContactEmail } from "@/ui/contact-email";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { plantFinderCopy } from "./plant-finder-copy";
import { operatorDetails } from "./legal-copy";
import { SiteShell } from "./site-shell";
import { ComparisonExample } from "./comparison-example";
import { pricedDay } from "./hour-cost";
import { PriceExample } from "./price-example";
import { MarketDay } from "./market-day";
import { Panorama } from "./panorama";
import { Opening } from "./opening";
import countries from "./countries.json";
import { konya } from "./places";
import stripStyles from "./home-decision-strip.module.css";
import styles from "./home.module.css";

function countryPlace(country: string) {
    if (!Object.hasOwn(countries, country)) return konya;
    const [name, latitude, longitude, zone] = countries[
        country as keyof typeof countries
    ] as [string, number, number, string];
    return { name, latitude, longitude, zone };
}

type DecisionTask = Readonly<{
    title: string;
    detail: string;
    href: string;
}>;

const enDecisionStrip: { heading: string; tasks: readonly DecisionTask[] } = {
    heading: "Explore before you sign up",
    tasks: [
        {
            title: "How we measure forecasts",
            detail: "See how day-ahead cutoffs freeze forecasts and keep outages separate.",
            href: methodologyPath,
        },
        {
            title: "Explore 15-minute solar ramps",
            detail: "Inspect quarter-hour SDAC imbalance and negative-price curtailment breakeven.",
            href: eu15Path,
        },
        {
            title: "Compare forecasts with actual generation",
            detail: "Scrub hour by hour through clear, cloudy, and outage examples above.",
            href: "#comparison",
        },
    ],
};

function decisionTasks(language: PublicLanguage): {
    heading: string;
    tasks: readonly DecisionTask[];
} {
    if (language === "en") return enDecisionStrip;
    const hasKupstGuide = Boolean(
        tryRequestBundle()?.articles.some(
            ({ meta }) => meta.path === kupstPath,
        ),
    );
    return {
        heading: "Hemen deneyin",
        tasks: [
            {
                title: "24 saatlik tahmini Excel'de dene",
                detail: "Örnek MWh sütununu ve Excel dosyasını kendi şablonunuzda test edin.",
                href: forecastFilePath,
            },
            hasKupstGuide
                ? {
                      title: "KÜPST ve dengesizliği hesapla",
                      detail: "Plandan sapmanın ve dengesizliğin bir saatlik bedelini TL olarak görün.",
                      href: kupstPath,
                  }
                : {
                      title: "İnverter kırpmasını ve KÜPST farkını gör",
                      detail: "Bulutun kırpma tavanı altındaki etkisini ve sapma farkını inceleyin.",
                      href: clippingLabPath,
                  },
            {
                title: "Arızanın plana etkisini gör",
                detail: "Köşk veya inverter arızasında açık GİP, KGÜP ve DBP sürelerini kontrol edin.",
                href: marketPages.outageCalculator.path,
            },
        ],
    };
}

function DecisionStrip({ language }: { language: PublicLanguage }) {
    const { heading, tasks } = decisionTasks(language);
    return (
        <section
            className={stripStyles.taskStrip}
            aria-labelledby="home-decision-strip"
            data-testid="home-decision-strip"
        >
            <h2 id="home-decision-strip">{heading}</h2>
            <div className={stripStyles.tasks}>
                {tasks.map(({ title, detail, href }) => (
                    <a key={href} href={href} className={stripStyles.taskLink}>
                        <article className={stripStyles.taskCard}>
                            <h3>
                                {title} <span aria-hidden="true">→</span>
                            </h3>
                            <p>{detail}</p>
                        </article>
                    </a>
                ))}
            </div>
        </section>
    );
}

function HourCost() {
    const bundle = tryRequestBundle();
    const day = pricedDay(bundle?.ruleData.rules ?? {});
    const hasGuide = bundle?.articles.some(
        ({ meta }) => meta.path === kupstPath,
    );
    return (
        day && (
            <PriceExample day={day} href={hasGuide ? kupstPath : undefined} />
        )
    );
}

export async function HomePage({ language }: { language: PublicLanguage }) {
    const copy = homeCopy[language];
    const tr = language === "tr";
    const place = countryPlace((await headers()).get("cf-ipcountry") ?? "");
    const { phone, address, country, email } = operatorDetails;
    return (
        <SiteShell language={language}>
            <main id="main-content" tabIndex={-1} className={styles.home}>
                <link
                    rel="stylesheet"
                    href={
                        "/solar/scenes.css?v=" +
                        (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                    }
                    precedence="default"
                />
                <Opening
                    tr={tr}
                    finderCopy={plantFinderCopy[language]}
                    place={place}
                    initial={new Date().getTime()}
                    contact={
                        <address>
                            {address[language]}, {country}{" "}
                            {phone && (
                                <a href={"tel:" + phone.replaceAll(" ", "")}>
                                    {phone}
                                </a>
                            )}
                            <ContactEmail label={email} />
                        </address>
                    }
                    lead={
                        <>
                            <h1>
                                {copy.title} <em>{copy.accent}</em>
                            </h1>
                            <p className={styles.intro}>{copy.intro}</p>
                        </>
                    }
                    elsewhere={
                        !tr && (
                            <p className={styles.elsewhere}>
                                Plant outside Türkiye?{" "}
                                <ContactEmail label="Write to us" />
                            </p>
                        )
                    }
                >
                    {tr && <HourCost />}
                    <MarketDay
                        tr={tr}
                        steps={copy.steps}
                        title={copy.process}
                    />
                    <section id="comparison" className={styles.proof}>
                        <div className={styles.proofHeading}>
                            <h2>{copy.comparison}</h2>
                            <p>{copy.basis}</p>
                        </div>
                        <ComparisonExample tr={tr} />
                    </section>
                    <div className={styles.resources}>
                        <section>
                            <h2>{copy.requirements}</h2>
                            <div className={styles.needs}>
                                {copy.plants.map(([title, text, cost]) => (
                                    <article key={title}>
                                        <h3>{title}</h3>
                                        {cost && <p>{cost}</p>}
                                        <p>{text}</p>
                                    </article>
                                ))}
                            </div>
                            <p className={styles.offer}>{copy.offer}</p>
                        </section>
                        <DecisionStrip language={language} />
                    </div>
                    <section className={styles.vision}>
                        <div className={styles.wrap}>
                            <h2>{copy.future}</h2>
                            <p>{copy.direction}</p>
                        </div>
                        <div className="solar-valley">
                            <Panorama />
                            <ol>
                                {copy.plans.map(([name, detail]) => (
                                    <li key={name}>
                                        <strong>{name}</strong>
                                        <span>{detail}</span>
                                    </li>
                                ))}
                            </ol>
                        </div>
                    </section>
                </Opening>
            </main>
        </SiteShell>
    );
}
