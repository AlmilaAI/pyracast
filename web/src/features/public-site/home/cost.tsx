import type { Language } from "@/i18n/language";
import { deviationPath } from "@/lib/deviation-metadata";
import { formatDay } from "@/lib/format/time";
import { homeCopy } from "../home-copy";
import { marketSample } from "../instruments/market-days";
import { dateLocales } from "../kgup-accuracy";
import { clockHour } from "./example-day";
import styles from "./home.module.css";
import { Bar, Icon } from "./icon";
import { shortfallHeading, type ShortfallDay } from "./shortfall-cost";

export function Cost({
    language,
    example,
}: {
    language: Language;
    example: ShortfallDay;
}) {
    const copy = homeCopy[language].home.cost;
    const tr = language === "tr";
    const { day, hours, dearest, cheapest, charges } = example;
    const cents = new Intl.NumberFormat(language, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    const price = new Intl.NumberFormat(language, { maximumFractionDigits: 2 });
    const money = (value: number) =>
        tr ? `${cents.format(value)} TL` : `₺${cents.format(value)}`;
    const share = (value: number) =>
        new Intl.NumberFormat(language, {
            style: "percent",
            maximumFractionDigits: 2,
        }).format(value);
    const { settled } = dearest;
    const [when, ...amounts] = shortfallHeading(example, language);
    const { firstHour, lastHour } = marketSample.period;
    const span = `${clockHour(firstHour)}–${clockHour(lastHour + 1)}`;
    return (
        <section id="hour-cost" className={`${styles.section} ${styles.cost}`}>
            <div className={styles.split}>
                <div>
                    <h2>
                        <span>{when}</span>{" "}
                        {amounts.map((line) => (
                            <span key={line}>{line} </span>
                        ))}
                    </h2>
                    <p className={styles.summary}>{copy.summary}</p>
                    <a className={styles.link} href={deviationPath[language]}>
                        {copy.link}
                        <Icon name="arrow" />
                    </a>
                    <div className={styles.math}>
                        <h3>{clockHour(dearest.hour)}</h3>
                        <dl>
                            <div>
                                <dt>{copy.dayAhead}</dt>
                                <dd>
                                    {price.format(dearest.dayAheadPrice)}{" "}
                                    {copy.unit}
                                </dd>
                            </div>
                            <div>
                                <dt>{copy.balancing}</dt>
                                <dd>
                                    {price.format(dearest.systemMarginalPrice)}{" "}
                                    {copy.unit}
                                </dd>
                            </div>
                            <div>
                                <dt>{copy.direction}</dt>
                                <dd>{copy.directions[dearest.direction]}</dd>
                            </div>
                            <div>
                                <dt>{copy.imbalance}</dt>
                                <dd>
                                    {price.format(settled.basePrice)} ×{" "}
                                    {cents.format(1 + dearest.k)} −{" "}
                                    {price.format(dearest.dayAheadPrice)} ={" "}
                                    {money(dearest.cost)}
                                </dd>
                            </div>
                            <div>
                                <dt>
                                    {tr
                                        ? "KGÜP 4 MWh ise KÜPST"
                                        : "4 MWh plan · KÜPST"}
                                </dt>
                                <dd>+ {money(charges.planned)}</dd>
                            </div>
                            <div>
                                <dt>
                                    {tr
                                        ? "KGÜP 3 MWh ise KÜPST"
                                        : "3 MWh plan · KÜPST"}
                                </dt>
                                <dd>{money(charges.revised)}</dd>
                            </div>
                        </dl>
                    </div>
                    <p className={styles.small}>
                        {tr
                            ? `Lisanslı GES, denge grubu dışında. Satış sabit. Talimat ve kısıt yok. KÜPST için tolerans ${share(example.tolerance)}, katsayı ${share(example.coefficient)}.`
                            : `Licensed solar plant outside a balance group. Sales fixed, no dispatch orders or constraints. KÜPST tolerance ${share(example.tolerance)}, rate ${share(example.coefficient)}.`}
                    </p>
                </div>
                <div className={styles.prices}>
                    <h3>
                        {copy.table}{" "}
                        <span>
                            · {formatDay(dateLocales[language], day, "long")}
                        </span>
                    </h3>
                    <table>
                        <thead>
                            <tr>
                                <th scope="col">{copy.hour}</th>
                                <th scope="col" colSpan={2}>
                                    {copy.column}
                                </th>
                            </tr>
                        </thead>
                        <tbody>
                            {hours.map((entry) => (
                                <tr
                                    key={entry.hour}
                                    data-named={
                                        entry === dearest || entry === cheapest
                                            ? ""
                                            : undefined
                                    }
                                >
                                    <th scope="row">{clockHour(entry.hour)}</th>
                                    <td>
                                        <Bar
                                            value={entry.cost}
                                            of={dearest.cost}
                                        />
                                    </td>
                                    <td>{cents.format(entry.cost)}</td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                    <p className={styles.small}>
                        {tr
                            ? `Fiyatlar: EPİAŞ, hesap: Pyracast, ${span}`
                            : `Prices: EPİAŞ, calculation: Pyracast, ${span}`}
                    </p>
                </div>
            </div>
        </section>
    );
}
