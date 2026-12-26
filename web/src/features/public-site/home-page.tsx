import { headers } from "next/headers";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { tryRequestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import { marketPages } from "@/lib/public-metadata";
import { ContactEmail } from "@/ui/contact-email";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { operatorDetails } from "./legal-copy";
import { SiteShell } from "./site-shell";
import { ComparisonExample } from "./comparison-example";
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
        <section className={styles.split}>
            <h2>Rehberler</h2>
            <div className={styles.rows}>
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

function Workflow({ title, rows }: { title: string; rows: string[][] }) {
    return (
        <div className={styles.split}>
            <h2>{title}</h2>
            <div className={styles.rows}>
                {rows.map(([heading, text]) => (
                    <article key={heading}>
                        <h3>{heading}</h3>
                        <p>{text}</p>
                    </article>
                ))}
            </div>
        </div>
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
                <Opening
                    tr={tr}
                    place={place}
                    initial={new Date().getTime()}
                    contact={
                        !tr && (
                            <p className={styles.elsewhere}>
                                Plant outside Türkiye?{" "}
                                <ContactEmail label="Write to us" />
                            </p>
                        )
                    }
                >
                    <h1>
                        {copy.title} <em>{copy.accent}</em>
                    </h1>
                    <p className={styles.intro}>{copy.intro}</p>
                </Opening>
                <section className={styles.split}>
                    <div>
                        <h2>{copy.comparison}</h2>
                        <p>{copy.basis}</p>
                        {tr && (
                            <a
                                className={styles.link}
                                href={marketPages.kupstCalculator.path}
                            >
                                Sapmanın bedelini hesaplayın ↗
                            </a>
                        )}
                    </div>
                    <ComparisonExample tr={tr} />
                </section>
                <section id="how" className={styles.band}>
                    <Workflow title={copy.process} rows={copy.steps} />
                </section>
                <section>
                    <Workflow title={copy.requirements} rows={copy.plants} />
                </section>
                <section className={styles.split}>
                    <h2>{copy.future}</h2>
                    <div className={styles.rows}>
                        {copy.plans.map((plan) => (
                            <p key={plan}>{plan}</p>
                        ))}
                    </div>
                </section>
                {tr && <Guides />}
                <section className={styles.close}>
                    <a href="#plant" className={styles.action}>
                        {copy.find} ↑
                    </a>
                    <address>
                        {address[language]}, {country}{" "}
                        {phone && (
                            <a href={"tel:" + phone.replaceAll(" ", "")}>
                                {phone}
                            </a>
                        )}
                        <ContactEmail label={email} />
                    </address>
                </section>
            </main>
        </SiteShell>
    );
}
