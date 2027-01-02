import type { Language } from "@/i18n/language";
import { MISSING } from "@/lib/format/number";
import { formatDay, shiftDay } from "@/lib/format/time";
import {
    kgupAccuracyPath,
    kgupAccuracyText,
} from "@/lib/kgup-accuracy-metadata";
import { siteName, siteOrigin } from "@/lib/public-metadata";
import { tryRequestBundle } from "@/lib/content/request";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import type { AccuracyFile } from "@/lib/kgup-accuracy-file";
import {
    accuracyFrom,
    accuracyGroups,
    dayRange,
    errorReduction,
    utc,
    type Accuracy,
    type AccuracyMonth,
} from "./kgup-accuracy";
import { AccuracyDays } from "./kgup-accuracy-days";
import { AccuracyChart } from "./kgup-accuracy-chart";
import { dateLocales } from "./date-locales";
import { kgupAccuracyCopy } from "./kgup-accuracy-copy";
import styles from "./kgup-accuracy.module.css";
import { SiteShell } from "./site-shell";
import { StructuredData } from "./structured-data";

// A share of AC power read as energy: 7 % is 0.7 MWh in each hour of such a plant.
const exampleMegawatts = 10;

function percentOf(language: Language) {
    const format = new Intl.NumberFormat(language, {
        style: "percent",
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    return (share: number | null) =>
        share === null ? MISSING : format.format(share);
}

function monthLabel(
    language: Language,
    { month, firstDay, lastDay }: AccuracyMonth,
) {
    const whole =
        firstDay === `${month}-01` && shiftDay(lastDay, 1).endsWith("-01");
    return new Intl.DateTimeFormat(dateLocales[language], {
        month: "long",
        ...(!whole && { day: "numeric" }),
        timeZone: "UTC",
    }).formatRange(utc(firstDay), utc(lastDay));
}

function Meaning({
    term,
    sentences,
}: {
    term: string;
    sentences: readonly (string | false)[];
}) {
    return (
        <div>
            <dt>{term}</dt>
            <dd>{sentences.filter(Boolean).join(" ")}</dd>
        </div>
    );
}

type Shown = { language: Language; accuracy: Accuracy };

async function methodPathOf(language: Language) {
    if (language === "en") return methodologyPath;
    return hasTurkishMethodologyGuide(await tryRequestBundle())
        ? turkishMethodologyPath
        : null;
}

function Totals({ language, accuracy: { totals } }: Shown) {
    const copy = kgupAccuracyCopy(language);
    const percent = percentOf(language);
    const energy = new Intl.NumberFormat(language, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    const change = new Intl.NumberFormat(language, {
        style: "percent",
        signDisplay: "exceptZero",
    });
    return (
        <table className={styles.totals} aria-labelledby="accuracy-result">
            <thead>
                <tr>
                    <td />
                    <th scope="col">{copy.model}</th>
                    <th scope="col">{copy.plan}</th>
                    <th scope="col">
                        {copy.closer}
                        <span>{copy.errorChange}</span>
                    </th>
                </tr>
            </thead>
            {(["ofAcPower", "ofOutput"] as const).map((measure) => (
                <tbody key={measure} data-measure={measure}>
                    <tr>
                        <th scope="rowgroup" colSpan={4}>
                            <strong>{copy[`${measure}Total`]}</strong>
                            {measure === "ofAcPower" && (
                                <span>{copy.perHour(exampleMegawatts)}</span>
                            )}
                        </th>
                    </tr>
                    {totals.map(({ group, plants, modelCloser, ...errors }) => (
                        <tr key={group} data-group={group}>
                            <th scope="row">{copy.groups[group]}</th>
                            {(["model", "plan"] as const).map((series) => (
                                <td key={series}>
                                    <strong>
                                        {percent(errors[measure][series])}
                                    </strong>
                                    {measure === "ofAcPower" && (
                                        <span>
                                            {energy.format(
                                                errors.ofAcPower[series] *
                                                    exampleMegawatts,
                                            )}{" "}
                                            MWh
                                        </span>
                                    )}
                                </td>
                            ))}
                            <td>
                                <strong>{`${modelCloser}/${plants}`}</strong>
                                {errors[measure].change !== null && (
                                    <span>
                                        {change.format(errors[measure].change)}
                                    </span>
                                )}
                            </td>
                        </tr>
                    ))}
                </tbody>
            ))}
        </table>
    );
}

function MonthTable({
    language,
    months,
}: {
    language: Language;
    months: readonly AccuracyMonth[];
}) {
    const copy = kgupAccuracyCopy(language);
    const percent = percentOf(language);
    return (
        <table>
            <caption>{copy.table}</caption>
            <colgroup />
            <colgroup />
            <colgroup span={2} />
            <colgroup span={2} />
            <thead>
                <tr>
                    <th scope="col" rowSpan={2}>
                        {copy.month}
                    </th>
                    <th scope="col" rowSpan={2}>
                        {copy.plantCount}
                    </th>
                    <th scope="colgroup" colSpan={2}>
                        {copy.ofAcPower}
                    </th>
                    <th scope="colgroup" colSpan={2}>
                        {copy.ofOutput}
                    </th>
                </tr>
                <tr>
                    <th scope="col">{copy.model}</th>
                    <th scope="col">{copy.plan}</th>
                    <th scope="col">{copy.model}</th>
                    <th scope="col">{copy.plan}</th>
                </tr>
            </thead>
            <tbody>
                {months.map((entry) => (
                    <tr key={entry.month} data-month={entry.month}>
                        <th scope="row">{monthLabel(language, entry)}</th>
                        <td>{entry.plants}</td>
                        <td>{percent(entry.ofAcPower.model)}</td>
                        <td>{percent(entry.ofAcPower.plan)}</td>
                        <td>{percent(entry.ofOutput.model)}</td>
                        <td>{percent(entry.ofOutput.plan)}</td>
                    </tr>
                ))}
            </tbody>
        </table>
    );
}

function Result({
    language,
    accuracy,
    methodPath,
}: Shown & { methodPath: string | null }) {
    const copy = kgupAccuracyCopy(language);
    const {
        calculatedOn,
        firstDay,
        lastDay,
        afterPrices,
        lowPriceStops,
        recordedOutages,
        yekListYear,
        plantsCompared,
        plantsWithPublicOutput,
    } = accuracy;
    return (
        <section className={styles.result} aria-labelledby="accuracy-result">
            <h2 id="accuracy-result">
                {copy.resultHeading},{" "}
                <span>{dayRange(language, firstDay, lastDay)}</span>
            </h2>
            <Totals language={language} accuracy={accuracy} />
            <dl className={styles.meanings}>
                <Meaning
                    term={copy.model}
                    sentences={[
                        copy.modelMeaning,
                        afterPrices && copy.lastBeforePlan,
                        recordedOutages && copy.recordedOutages,
                    ]}
                />
                <Meaning
                    term={copy.plan}
                    sentences={[copy.planMeaning, copy.planUpdates]}
                />
            </dl>
            <a className={styles.action} href={proofRequestPath(language)}>
                {copy.action}
            </a>
            <dl>
                {lowPriceStops && (
                    <Meaning
                        term={copy.lowPriceStops}
                        sentences={[copy.lowPriceStopsMeaning]}
                    />
                )}
                <Meaning
                    term={copy.scope}
                    sentences={[
                        copy.scopeMeaning(
                            plantsCompared,
                            plantsWithPublicOutput,
                        ),
                        copy.groupMeaning(yekListYear),
                    ]}
                />
                <div>
                    <dt>{copy.source}</dt>
                    <dd>
                        {copy.sourceMeaning(formatDay(language, calculatedOn))}{" "}
                        {methodPath && <a href={methodPath}>{copy.method}</a>}
                    </dd>
                </div>
            </dl>
        </section>
    );
}

function Monthly({ language, accuracy: { monthly, errorTicks } }: Shown) {
    const copy = kgupAccuracyCopy(language);
    return (
        <section className={styles.monthly} aria-labelledby="accuracy-monthly">
            <h2 id="accuracy-monthly">{copy.monthly}</h2>
            <fieldset>
                <legend>{copy.chooseGroup}</legend>
                {accuracyGroups.map((group) => (
                    <label key={group}>
                        <input
                            type="radio"
                            name="accuracy-group"
                            value={group}
                            defaultChecked={group === "yekdem"}
                        />
                        {copy.groups[group]}
                    </label>
                ))}
            </fieldset>
            {monthly.map(({ group, months }) => {
                const heading = `accuracy-monthly-${group}`;
                return (
                    <section
                        key={group}
                        data-group={group}
                        aria-labelledby={heading}
                    >
                        <h3 id={heading}>{copy.groups[group]}</h3>
                        <AccuracyChart
                            language={language}
                            months={months}
                            ticks={errorTicks}
                        />
                        <MonthTable language={language} months={months} />
                    </section>
                );
            })}
        </section>
    );
}

function AccuracyData({
    language,
    file,
}: {
    language: Language;
    file: AccuracyFile;
}) {
    const { title, description } = kgupAccuracyText(language, file);
    return (
        <StructuredData
            data={{
                "@type": "Dataset",
                name: title,
                description,
                url: siteOrigin + kgupAccuracyPath(language),
                inLanguage: language,
                temporalCoverage: `${file.total.first_day}/${file.total.last_day}`,
                spatialCoverage: { "@type": "Place", name: "Türkiye" },
                dateModified: file.calculated_on,
                isAccessibleForFree: true,
                isBasedOn: "https://seffaflik.epias.com.tr/",
                creator: {
                    "@type": "Organization",
                    "@id": `${siteOrigin}/#organization`,
                    name: siteName,
                    url: `${siteOrigin}/`,
                },
            }}
        />
    );
}

export async function KgupAccuracyPage({
    language,
    file,
}: {
    language: Language;
    file: AccuracyFile;
}) {
    const copy = kgupAccuracyCopy(language);
    const accuracy = accuracyFrom(file);
    const reduction = errorReduction(file.total, language)?.short;
    return (
        <SiteShell
            language={language}
            page="kgup-accuracy"
            currentPath={kgupAccuracyPath(language)}
        >
            <AccuracyData language={language} file={file} />
            <main id="main-content" tabIndex={-1} className={styles.page}>
                <header>
                    <p>{copy.audience}</p>
                    <h1>
                        {copy.heading(
                            accuracy.modelCloser,
                            accuracy.plantsCompared,
                        )}{" "}
                        <em>{copy.headingAccent}</em>
                    </h1>
                </header>
                {(file.days || reduction) && (
                    <section
                        className={styles.daily}
                        aria-labelledby="accuracy-daily"
                    >
                        <div>
                            <h2 id="accuracy-daily">
                                {reduction ?? copy.daily}
                            </h2>
                            <p>{copy.sum}</p>
                        </div>
                        {file.days && (
                            <>
                                <p>
                                    {reduction && <span>{copy.daily} · </span>}
                                    {dayRange(
                                        language,
                                        accuracy.firstDay,
                                        accuracy.lastDay,
                                    )}{" "}
                                    · {file.days.length}{" "}
                                    {language === "en" && file.days.length === 1
                                        ? "day"
                                        : copy.days}{" "}
                                    · EPİAŞ
                                </p>
                                <AccuracyDays
                                    language={language}
                                    label={copy.daily}
                                    days={file.days}
                                />
                            </>
                        )}
                    </section>
                )}
                <Result
                    language={language}
                    accuracy={accuracy}
                    methodPath={await methodPathOf(language)}
                />
                <Monthly language={language} accuracy={accuracy} />
            </main>
        </SiteShell>
    );
}
