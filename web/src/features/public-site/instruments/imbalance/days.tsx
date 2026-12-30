"use client";

import { useMemo, useRef, useState, type CSSProperties } from "react";
import { decimal, energyPrice } from "@/lib/content/figures";
import { formatDay, shiftDay } from "@/lib/format/time";
import { canPriceImbalance, imbalanceRules } from "@/lib/imbalance";
import type { MarketRuleBook } from "@/lib/market-rules";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import { DragRange } from "../drag-range";
import { hourSpan } from "../gates";
import kit from "../instrument.module.css";
import { expandPrices, hoursAt, pricesOf, type PriceRow } from "../load-prices";
import type { MarketHour } from "../market-days";
import { scaleTop, share } from "../money-scale";
import shared from "../stage.module.css";
import { useCase } from "./case";
import { noon } from "../day-range";
import { perUnit } from "./model";
import { lira } from "./texts";
import styles from "./page.module.css";

const readyMoney = 3000;

function compare(prices: MarketHour[], start: string, book: MarketRuleBook) {
    const days = prices.flatMap((price, index) => {
        const date = shiftDay(start, index);
        if (!canPriceImbalance(book, date)) return [];
        const cost = perUnit(
            { ...price, soldMwh: 1, producedMwh: 0, inGroup: false },
            imbalanceRules(book, price.direction, date)!,
        );
        if (cost.short === null || cost.long === null) return [];
        return {
            ...price,
            short: cost.short,
            long: cost.long,
            date,
            side:
                cost.short > cost.long
                    ? "short"
                    : cost.short < cost.long
                      ? "long"
                      : "even",
            most: Math.max(cost.short, cost.long),
        };
    });
    const on = (side: string) =>
        days.filter((day) => day.side === side).sort((a, b) => b.most - a.most);
    const [short, even, long] = [on("short"), on("even"), on("long")];
    return {
        days: [...short, ...even, ...long],
        short: short.length,
        even: even.length,
        long: long.length,
    };
}

export function Days({
    prices,
    start,
    initialDay,
    period,
    hours,
}: {
    prices: PriceRow[];
    start: string;
    initialDay: string;
    period: string;
    hours: number[];
}) {
    const { book, act } = useCase();
    const enabled = useClientEnabled();
    const [shown, show] = useState(() => ({
        hour: noon,
        prices: expandPrices(prices),
    }));
    const [date, pick] = useState(initialDay);
    const [listed, list] = useState(false);
    const wanted = useRef(noon);
    const { days, short, even, long } = useMemo(
        () => compare(shown.prices, start, book),
        [shown, start, book],
    );
    if (!days.length) return null;
    const index = Math.max(
        0,
        days.findIndex((day) => day.date === date),
    );
    const day = days[index]!;
    const top = scaleTop(Math.max(...days.map(({ most }) => most)), readyMoney);

    async function choose(hour: number) {
        wanted.current = hour;
        const loaded = await hoursAt(hour);
        if (loaded && wanted.current === hour) show({ hour, prices: loaded });
    }
    async function calculate() {
        const { hour } = shown;
        const known = await pricesOf(day.date);
        act({ type: "day", day: day.date, prices: known, hour });
        document.getElementById("hesapla")!.scrollIntoView();
    }

    return (
        <div className={styles.archive}>
            <p>
                {period}{" "}
                <select
                    id="imbalance-compare-hour"
                    name="compareHour"
                    aria-label="Karşılaştırma saati"
                    className={kit.inlineSelect}
                    disabled={!enabled}
                    value={shown.hour}
                    onChange={(event) =>
                        void choose(Number(event.target.value))
                    }
                >
                    {hours.map((hour) => (
                        <option key={hour} value={hour}>
                            {hourSpan(hour)}
                        </option>
                    ))}
                </select>
            </p>
            <div className={styles.sides}>
                <span className={styles.key} data-look="loss">
                    {short} gün eksik pahalı
                </span>
                <span className={styles.key} data-look="long">
                    {long} gün fazla pahalı
                </span>
                {even > 0 && (
                    <span className={styles.key} data-look="even">
                        {even} gün eşit
                    </span>
                )}
            </div>
            <div className={styles.drawing}>
                <div aria-hidden="true">
                    {days.map(({ date: each, side, most }) => (
                        <i
                            key={each}
                            className={kit.hang}
                            data-side={side}
                            data-picked={each === date}
                            style={
                                {
                                    "--paid": Number(
                                        (100 * share(most, top)).toFixed(1),
                                    ),
                                } as CSSProperties
                            }
                        />
                    ))}
                </div>
                <div className={styles.scale} aria-hidden="true">
                    {[1, 2].map((half) => (
                        <span key={half}>
                            {decimal((top * half) / 2)}
                            {half === 2 && " TL"}
                        </span>
                    ))}
                </div>
                <DragRange
                    label="Günü seçin"
                    min={0}
                    max={days.length - 1}
                    value={index}
                    valueText={`${formatDay("tr", day.date)}, 1 MWh eksik ${lira(day.short)}, 1 MWh fazla ${lira(day.long)}`}
                    onChange={(at) => pick(days[at]!.date)}
                />
            </div>
            <div className={styles.day}>
                <p>
                    <strong>{formatDay("tr", day.date)}</strong>
                    <small>
                        PTF {decimal(day.dayAheadPrice)}, SMF{" "}
                        {energyPrice(day.systemMarginalPrice)}
                    </small>
                </p>
                <dl>
                    <div>
                        <dt>1 MWh eksik</dt>
                        <dd>{lira(day.short)}</dd>
                    </div>
                    <div>
                        <dt>1 MWh fazla</dt>
                        <dd>{lira(day.long)}</dd>
                    </div>
                </dl>
                <button
                    type="button"
                    className={kit.controls}
                    onClick={() => void calculate()}
                >
                    Bu saati aç ↑
                </button>
            </div>
            <p className={shared.line}>
                {even > 0 && `${even} gün eşit. `}
                Pahalı yön saat geçince belli olur.
            </p>
            <details
                className={kit.controls}
                onToggle={(event) => list(event.currentTarget.open)}
            >
                <summary>{days.length} günün tablosu</summary>
                {listed && (
                    <table aria-label="Günlere göre 1 MWh hatanın bedeli">
                        <thead>
                            <tr>
                                <th scope="col">Gün</th>
                                <th scope="col">1 MWh eksik</th>
                                <th scope="col">1 MWh fazla</th>
                            </tr>
                        </thead>
                        <tbody>
                            {days
                                .toSorted((a, b) =>
                                    a.date.localeCompare(b.date),
                                )
                                .map((row) => (
                                    <tr key={row.date}>
                                        <th scope="row">
                                            {formatDay("tr", row.date, "short")}
                                        </th>
                                        <td>{lira(row.short)}</td>
                                        <td>{lira(row.long)}</td>
                                    </tr>
                                ))}
                        </tbody>
                    </table>
                )}
            </details>
        </div>
    );
}
