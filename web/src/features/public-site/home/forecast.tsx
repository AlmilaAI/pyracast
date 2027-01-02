import type { Language } from "@/i18n/language";
import { publicPath } from "@/lib/public-metadata";
import { homeCopy } from "../home-copy";
import { ForecastTable } from "./forecast-table";
import styles from "./home.module.css";
import { Icon } from "./icon";

const suppliers = ["ECMWF", "Google", "DWD", "Met Office", "NOAA"];

export function Forecast({ language }: { language: Language }) {
    const copy = homeCopy[language].home;
    const { title, days, updates, by, steps, fault, mail, follow, weather } =
        copy.forecast;
    return (
        <section id="how" className={`${styles.section} ${styles.forecast}`}>
            <div className={styles.split}>
                <div className={styles.steps}>
                    <h2>{title}</h2>
                    <p className={styles.summary}>{days}</p>
                    <p>{updates}</p>
                    {steps.map(({ at, name, text }) => (
                        <div key={at}>
                            <h3>
                                {by} {at} <span>{name}</span>
                            </h3>
                            <p>{text}</p>
                        </div>
                    ))}
                    <div>
                        <h3>{fault.name}</h3>
                        <p>{fault.text}</p>
                    </div>
                    <p className={styles.mail}>
                        <Icon name="mail" />
                        {mail}
                    </p>
                    <p className={styles.small}>{follow}</p>
                    <a
                        className={styles.weather}
                        href={publicPath(language, "data-sources")}
                    >
                        {weather}:{" "}
                        {suppliers.map((name, index) => (
                            <span key={name}>
                                {name}
                                {index < suppliers.length - 1 && ", "}
                            </span>
                        ))}
                    </a>
                </div>
                <ForecastTable
                    language={language}
                    copy={copy.table}
                    sheet={copy.sheet}
                />
            </div>
        </section>
    );
}
