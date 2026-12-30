"use client";

import type { Language } from "@/i18n/language";
import { firstComparisonMonth } from "@/features/proof-request/proof-request-copy";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import type { MarketMonth } from "@/lib/market-month";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { dayName, hourSpan, labels, weekday } from "./copy";
import { lira, type Result } from "./model";
import { costliestHourOf } from "./picture";
import styles from "./page.module.css";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);

function RankRow({
    label,
    sale,
    planCost,
    maxVal,
    tl,
    onClick,
}: {
    label: string;
    sale: number;
    planCost: number;
    maxVal: number;
    tl: (v: number) => string;
    onClick: () => void;
}) {
    return (
        <li>
            <button type="button" onClick={onClick}>
                <b>{label}</b>
                <span className={styles.barline} aria-hidden="true">
                    <i
                        className={styles.sale}
                        style={{ width: `${(100 * sale) / maxVal}%` }}
                    />
                    <i
                        className={styles.plan}
                        style={
                            planCost > 0
                                ? { width: `${(100 * planCost) / maxVal}%` }
                                : { width: 0, border: 0 }
                        }
                    />
                </span>
                <strong>{tl(Math.round(sale + planCost))}</strong>
            </button>
        </li>
    );
}

function Rankings({
    result,
    month,
    language,
    onGo,
    tl,
}: {
    result: Result;
    month: string;
    language: Language;
    onGo: (hourIndex: number) => void;
    tl: (v: number) => string;
}) {
    const tr = language === "tr";
    const topDays = result.highestDays;
    const topHours = result.highest.filter(
        (h) => h.cost && h.cost.combined.gt(0),
    );
    if (!topDays.length && !topHours.length) return null;

    const totalAll = result.summary.cost?.combined.toNumber() ?? 0;
    const dayShare =
        totalAll > 0 && topDays.length > 0
            ? Math.round(
                  (100 *
                      topDays.reduce(
                          (s, d) =>
                              s + (d.summary.cost?.combined.toNumber() ?? 0),
                          0,
                      )) /
                      totalAll,
              )
            : null;
    const hourShare =
        totalAll > 0 && topHours.length > 0
            ? Math.round(
                  (100 *
                      topHours.reduce(
                          (s, h) => s + (h.cost?.combined.toNumber() ?? 0),
                          0,
                      )) /
                      totalAll,
              )
            : null;
    const dayMax = topDays[0]?.summary.cost?.combined.toNumber() || 1;
    const hourMax = topHours[0]?.cost?.combined.toNumber() || 1;

    return (
        <div className={styles.below} data-lang={language}>
            <section>
                <h2>
                    {tr ? "En pahalı 5 gün" : "Costliest 5 days"}
                    {dayShare !== null && (
                        <small>
                            {tr
                                ? `toplamdaki payı %${dayShare}`
                                : `${dayShare}% of the total`}
                        </small>
                    )}
                </h2>
                <ol className={styles.top}>
                    {topDays.map((d) => (
                        <RankRow
                            key={d.day}
                            label={`${dayName(month, d.index, language, true)} ${weekday(month, d.index, language, true)}`}
                            sale={d.summary.cost?.loss.toNumber() ?? 0}
                            planCost={d.summary.cost?.kupst.toNumber() ?? 0}
                            maxVal={dayMax}
                            tl={tl}
                            onClick={() =>
                                onGo(d.index * 24 + costliestHourOf(d))
                            }
                        />
                    ))}
                </ol>
            </section>
            <section>
                <h2>
                    {tr ? "En pahalı 5 saat" : "Costliest 5 hours"}
                    {hourShare !== null && (
                        <small>
                            {tr
                                ? `toplamdaki payı %${hourShare}`
                                : `${hourShare}% of the total`}
                        </small>
                    )}
                </h2>
                <ol className={`${styles.top} ${styles.topHours}`}>
                    {topHours.map((h) => {
                        const d = Math.floor(h.index / 24);
                        const hr = h.index % 24;
                        return (
                            <RankRow
                                key={h.index}
                                label={`${dayName(month, d, language, true)} ${hourSpan(hr, hr + 1)}`}
                                sale={h.cost?.loss.toNumber() ?? 0}
                                planCost={h.cost?.kupst.toNumber() ?? 0}
                                maxVal={hourMax}
                                tl={tl}
                                onClick={() => onGo(h.index)}
                            />
                        );
                    })}
                </ol>
            </section>
        </div>
    );
}

function DayTable({
    result,
    month,
    language,
    onGo,
    f0,
    f2,
}: {
    result: Result;
    month: string;
    language: Language;
    onGo: (hourIndex: number) => void;
    f0: Intl.NumberFormat;
    f2: Intl.NumberFormat;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const hasMissing = result.missing.length > 0;
    return (
        <details className={styles.fold}>
            <summary>
                {tr
                    ? `${result.days.length} günün tablosu`
                    : `Table of ${result.days.length} days`}
            </summary>
            <table className={styles.all}>
                <thead>
                    <tr>
                        <th>{tr ? "Gün" : "Day"}</th>
                        <th className={styles.wide}>{t.output} (MWh)</th>
                        <th>{t.loss} (TL)</th>
                        <th>{t.kupst} (TL)</th>
                        <th>{t.combined} (TL)</th>
                        {hasMissing && (
                            <th>{tr ? "Eksik saat" : "Hours missing"}</th>
                        )}
                    </tr>
                </thead>
                <tbody>
                    {result.days.map((d) => {
                        const rowTotals = d.summary.cost
                            ? lira(d.summary.cost.loss, d.summary.cost.kupst)
                            : null;
                        const outSum = d.hours.reduce(
                            (a, q) =>
                                q.unpublished
                                    ? a
                                    : a + Number(q.energy[2] ?? 0),
                            0,
                        );
                        return (
                            <tr key={d.day}>
                                <th scope="row">
                                    <button
                                        type="button"
                                        className={styles.link}
                                        onClick={() =>
                                            onGo(
                                                d.index * 24 +
                                                    costliestHourOf(d),
                                            )
                                        }
                                    >
                                        {dayName(month, d.index, language)}
                                    </button>
                                </th>
                                <td className={styles.wide}>
                                    {d.published > 0 ? f2.format(outSum) : "—"}
                                </td>
                                <td>
                                    {rowTotals ? f0.format(rowTotals[0]) : "—"}
                                </td>
                                <td>
                                    {rowTotals ? f0.format(rowTotals[1]) : "—"}
                                </td>
                                <td>
                                    <b>
                                        {rowTotals
                                            ? f0.format(rowTotals[2])
                                            : "—"}
                                    </b>
                                </td>
                                {hasMissing && (
                                    <td>{d.missing > 0 ? d.missing : ""}</td>
                                )}
                            </tr>
                        );
                    })}
                </tbody>
            </table>
        </details>
    );
}

export function BelowFold({
    result,
    market,
    month,
    language,
    priceFloor,
    onGo,
    f0,
    f2,
}: {
    result: Result | null;
    market: MarketMonth | null;
    month: string;
    language: Language;
    priceFloor: number | null;
    onGo: (hourIndex: number) => void;
    f0: Intl.NumberFormat;
    f2: Intl.NumberFormat;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const tl = (v: number) => `${f0.format(v)} TL`;

    return (
        <>
            {result && (
                <Rankings
                    result={result}
                    month={month}
                    language={language}
                    onGo={onGo}
                    tl={tl}
                />
            )}

            <div className={styles.folds}>
                {result && (
                    <DayTable
                        result={result}
                        month={month}
                        language={language}
                        onGo={onGo}
                        f0={f0}
                        f2={f2}
                    />
                )}
                <details className={styles.fold}>
                    <summary>
                        {tr ? "Nasıl hesaplanıyor?" : "How is it worked out?"}
                    </summary>
                    <div className={styles.how}>
                        <p>
                            {tr
                                ? "Her saat ayrı hesaplanır ve toplanır. Bir saatin fazlası başka saatin eksiğini kapatmaz."
                                : "Each hour is priced on its own, then added up. A surplus in one hour does not cover a shortage in another."}
                        </p>
                        <p>
                            <b>{t.loss}:</b>{" "}
                            {tr
                                ? "Eksiğinizi PTF ve SMF'nin yükseğinden geri alır, fazlanızı düşüğünden satarsınız. Fiyat çok düşükse fazla için de siz ödersiniz. Tutar, PTF'den satmış olmaya göre kaybınızdır."
                                : "You buy a shortage back at the higher of PTF and SMF and sell a surplus at the lower. When prices are very low you pay for the surplus too. The figure is your loss against selling at PTF."}{" "}
                            <a href={imbalancePath}>
                                {tr
                                    ? "Tek saatte görün"
                                    : "See it for one hour"}
                            </a>
                        </p>
                        <p>
                            <b>{t.kupst}:</b>{" "}
                            {tr
                                ? `KGÜP'ten farkın toleransı aşan kısmı, o saatin yüksek fiyatı${priceFloor !== null ? ` (en az ${f0.format(priceFloor)} TL/MWh)` : ""} ve katsayıyla çarpılır.`
                                : `The difference from the KGÜP beyond the tolerance, times the hour's higher price${priceFloor !== null ? ` (at least TRY ${f0.format(priceFloor)}/MWh)` : ""} and the rate.`}{" "}
                            <a href={kupstPath}>
                                {tr
                                    ? "Tek saatte görün"
                                    : "See it for one hour"}
                            </a>
                        </p>
                        <p>
                            <b>{tr ? "Kim öder?" : "Who pays?"}</b>{" "}
                            {tr
                                ? "Kendiniz satıyorsanız siz. Toplayıcıyla çalışıyorsanız payınızı sözleşmeniz belirler. Dengeden sorumlu grup mahsuplaşması, havuz ve destek ödemeleri bu tutarda yoktur."
                                : "You, if you sell for yourself. With an aggregator, your contract sets your share. Balance group netting, pooling and support payments are not included."}
                        </p>
                        {market && (
                            <p>
                                {tr ? "Fiyatlar: " : "Prices: "}
                                {t.source(market.checked)}.{" "}
                                {t.settlement(market.settled)}
                            </p>
                        )}
                    </div>
                </details>
            </div>

            <section className={styles.next}>
                <div>
                    <h2>
                        {tr
                            ? "KGÜP'ünüzü tahminimizle karşılaştırın"
                            : "Compare your KGÜP with our forecast"}
                    </h2>
                    <p>
                        {tr
                            ? `KGÜP tahminimiz, ilk KGÜP'ünüz ve üretiminiz tek sayfada. İlk karşılaştırmalar ${firstComparisonMonth.tr} için.`
                            : `Our KGÜP forecast, your first KGÜP and your output on one page. First comparisons are for ${firstComparisonMonth.en}.`}
                    </p>
                </div>
                <a className={styles.btn} href={proofRequestPath(language)}>
                    {tr ? "Karşılaştırma isteyin →" : "Request a comparison →"}
                </a>
            </section>
        </>
    );
}
