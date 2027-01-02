import { Fragment } from "react";
import type { Language } from "@/i18n/language";
import { publicPath } from "@/lib/public-metadata";
import { homeCopy } from "../home-copy";
import { clock, type gatesOf } from "../instruments/gates";
import { ForecastTable } from "./forecast-table";
import styles from "./home.module.css";
import { Icon } from "./icon";

const suppliers = ["ECMWF", "Google", "DWD", "Met Office", "NOAA"];

export function Forecast({
    language,
    gates,
}: {
    language: Language;
    /** Tomorrow's deadlines; without them the page names none. */
    gates: ReturnType<typeof gatesOf>;
}) {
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
                    {(["offers", "plan"] as const).map((step) => (
                        <div key={step}>
                            <h3>
                                {gates && `${by} ${clock(gates[step])} `}
                                <span>{steps[step].name}</span>
                            </h3>
                            <p>{steps[step].text}</p>
                        </div>
                    ))}
                    {gates && (
                        <div>
                            <h3>{fault.name}</h3>
                            <p>
                                {fault.text.replaceAll(
                                    "{minutes}",
                                    String(gates.planGate),
                                )}
                            </p>
                        </div>
                    )}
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
                            <Fragment key={name}>
                                {index > 0 && ", "}
                                <span>{name}</span>
                            </Fragment>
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
