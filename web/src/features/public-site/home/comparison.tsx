import type { Language } from "@/i18n/language";
import { MISSING } from "@/lib/format/number";
import { kgupAccuracyPath } from "@/lib/kgup-accuracy-metadata";
import { homeCopy } from "../home-copy";
import { dateLocales } from "../date-locales";
import { dayRange, utc } from "../kgup-accuracy";
import type { AccuracyClaims } from "./claims";
import { Bar, Icon } from "./icon";
import styles from "./home.module.css";

function percentOf(language: Language) {
    const format = new Intl.NumberFormat(language, {
        style: "percent",
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    return (share: number | null) =>
        share === null ? MISSING : format.format(share);
}

const series = ["model", "plan"] as const;

/** Under the first screen: mean error of the model and of the first plan. */
export function AccuracyProof({
    language,
    claims: { overall, lower, firstDay, lastDay },
}: {
    language: Language;
    claims: AccuracyClaims;
}) {
    const { proof, comparison } = homeCopy[language].home;
    const percent = percentOf(language);
    const most = Math.max(overall.model, overall.plan);
    return (
        <div className={styles.proof}>
            <h2>
                <span>{proof.heading}</span> {lower && <b>{lower}</b>}
            </h2>
            {series.map((name) => (
                <p key={name} className={styles.metric} data-series={name}>
                    <span>{comparison[name]}</span>
                    <Bar value={overall[name]} of={most} />
                    <b>{percent(overall[name])}</b>
                </p>
            ))}
            <p className={styles.small}>
                {dayRange(language, firstDay, lastDay)} · {proof.hours}
            </p>
        </div>
    );
}

export function AccuracyScore({ claims }: { claims: AccuracyClaims }) {
    return (
        <div className={styles.caption}>
            <a href="#comparison" className={styles.score}>
                {claims.closer}
                <span>/</span>
                <b>{claims.plants}</b>
            </a>
            <p>{claims.score}</p>
        </div>
    );
}

function Pair({
    copy,
    percent,
    errors,
}: {
    copy: { model: string; plan: string };
    percent: (share: number | null) => string;
    errors: { model: number | null; plan: number | null };
}) {
    return series.map((name) => (
        <span key={name} data-series={name}>
            <i className={styles.sr}>{copy[name]} </i>
            {percent(errors[name])}
        </span>
    ));
}

export function Comparison({
    language,
    claims,
    methodPath,
}: {
    language: Language;
    claims: AccuracyClaims;
    methodPath: string | null;
}) {
    const copy = homeCopy[language].home.comparison;
    const percent = percentOf(language);
    const { groups, months } = claims;
    const most = Math.max(
        ...months.flatMap(({ ofAcPower }) => [ofAcPower.model, ofAcPower.plan]),
    );
    const month = new Intl.DateTimeFormat(dateLocales[language], {
        month: "short",
        timeZone: "UTC",
    });
    return (
        <section id="comparison" className={styles.section}>
            <p className={styles.audience}>{claims.audience}</p>
            <div className={styles.heading}>
                <h2>{claims.heading}</h2>
                <a className={styles.link} href={kgupAccuracyPath(language)}>
                    {claims.days}
                    <Icon name="arrow" />
                </a>
            </div>
            <p className={styles.summary}>{claims.method}</p>
            <div className={styles.split}>
                <div className={styles.breakdown}>
                    <p className={styles.legend}>
                        {series.map((name) => (
                            <b key={name} data-series={name}>
                                {copy[name]}
                            </b>
                        ))}
                    </p>
                    <div className={styles.wide}>
                        <table>
                            <thead>
                                <tr>
                                    <th scope="col">{copy.plants}</th>
                                    <th scope="col">{copy.ofAcPower}</th>
                                    <th scope="col">{copy.ofOutput}</th>
                                </tr>
                            </thead>
                            <tbody>
                                {groups.map(
                                    ({
                                        group,
                                        plants,
                                        ofAcPower,
                                        ofOutput,
                                    }) => (
                                        <tr key={group}>
                                            <th scope="row">
                                                {copy.groups[group]} · {plants}
                                            </th>
                                            {[ofAcPower, ofOutput].map(
                                                (errors, index) => (
                                                    <td key={index}>
                                                        <Pair
                                                            copy={copy}
                                                            percent={percent}
                                                            errors={errors}
                                                        />
                                                    </td>
                                                ),
                                            )}
                                        </tr>
                                    ),
                                )}
                            </tbody>
                        </table>
                    </div>
                    {methodPath && (
                        <a className={styles.link} href={methodPath}>
                            {copy.method}
                            <Icon name="arrow" />
                        </a>
                    )}
                </div>
                <div className={styles.monthly}>
                    <h3>{copy.monthly}</h3>
                    <ul>
                        {months.map((entry) => (
                            <li key={entry.month}>
                                <span>{month.format(utc(entry.firstDay))}</span>
                                <div className={styles.stacks}>
                                    {series.map((name) => (
                                        <div key={name} data-series={name}>
                                            <Bar
                                                value={entry.ofAcPower[name]}
                                                of={most}
                                            />
                                        </div>
                                    ))}
                                </div>
                                <Pair
                                    copy={copy}
                                    percent={percent}
                                    errors={entry.ofAcPower}
                                />
                            </li>
                        ))}
                    </ul>
                </div>
            </div>
            <div className={styles.sources}>
                {claims.everyMonth && <b>{claims.everyMonth}</b>}
                <p>
                    {[...claims.coverage, copy.data, copy.calculation].map(
                        (part) => (
                            <span key={part}>{part} </span>
                        ),
                    )}
                </p>
            </div>
        </section>
    );
}
