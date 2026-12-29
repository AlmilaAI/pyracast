import { headers } from "next/headers";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { tryRequestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import { kupstPath } from "@/lib/content/paths";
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
import styles from "./home.module.css";

function countryPlace(country: string) {
    if (!Object.hasOwn(countries, country)) return konya;
    const [name, latitude, longitude, zone] = countries[
        country as keyof typeof countries
    ] as [string, number, number, string];
    return { name, latitude, longitude, zone };
}

function Guides() {
    const bundle = tryRequestBundle();
    if (!bundle?.articles.length) return null;
    const today = plantDay("Europe/Istanbul");
    return (
        <section>
            <h2>Rehberler</h2>
            <div className={styles.questions}>
                {bundle.articles.slice(0, 3).map(({ meta }) => (
                    <a key={meta.path} href={meta.path}>
                        {withFigures(
                            meta.title,
                            bundle.ruleData,
                            today,
                            articleLocalData(meta),
                        )}{" "}
                        ↗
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
                    <section className={styles.proof}>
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
                        {tr && <Guides />}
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
