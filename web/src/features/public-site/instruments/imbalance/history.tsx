import { useEffect, useMemo, useRef, useState } from "react";
import { energyPrice } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import { imbalanceRules } from "@/lib/imbalance";
import type { MarketRuleBook } from "@/lib/market-rules";
import tr from "@/features/public-site/imbalance-calculator.tr.json";
import { deliveryHours, hourSpan } from "../gates";
import { DragRange } from "../drag-range";
import { linePath, linearScale } from "../drawing";
import { marketSample, marketHours } from "../market-days";
import { perUnit, tl } from "./model";
import css from "./page.module.css";

const { period, source, dates } = marketSample;
type Archive = {
    rules: MarketRuleBook;
    load: (day: string, hour: number) => void;
};

function compare(hour: number, rules: MarketRuleBook) {
    return dates.map((date) => {
        const price = marketHours(date, hour, hour)[0]!;
        return {
            date,
            ...price,
            ...perUnit(
                { ...price, soldMwh: 1, producedMwh: 0, inGroup: false },
                imbalanceRules(rules, price.direction, date)!,
            ),
        };
    });
}

function Range({ rules, load }: Archive) {
    const [hour, setHour] = useState(12);
    const [index, select] = useState(dates.indexOf("2026-12-10"));
    const rows = useMemo(() => compare(hour, rules), [hour, rules]);
    const row = rows[index]!;
    const short = rows.filter((r) => r.short > r.long).length;
    const long = rows.filter((r) => r.long > r.short).length;
    const height = linearScale(
        [0, Math.max(...rows.flatMap((r) => [r.short, r.long]))],
        [0, 48],
    );
    const path = (side: "short" | "long") =>
        rows
            .map((r, i) => {
                const end = 50 + (side === "short" ? -1 : 1) * height(r[side]);
                return (
                    linePath([
                        [i + 0.12, 50],
                        [i + 0.12, end],
                        [i + 0.88, end],
                        [i + 0.88, 50],
                    ]) + "Z"
                );
            })
            .join("");
    return (
        <>
            <label>
                Aynı hata, başka saat
                <select
                    value={hour}
                    onChange={(e) => setHour(Number(e.target.value))}
                >
                    {deliveryHours
                        .slice(period.firstHour, period.lastHour + 1)
                        .map((_, i) => (
                            <option key={i} value={period.firstHour + i}>
                                {hourSpan(period.firstHour + i)}
                            </option>
                        ))}
                </select>
            </label>
            <p>
                <b>{short} gün eksik</b>, <strong>{long} gün fazla</strong>{" "}
                üretim daha pahalıydı. {rows.length - short - long} gün iki
                kayıp eşitti.
            </p>
            <div className={css.range}>
                <svg
                    width="100%"
                    height="100%"
                    viewBox={`0 0 ${rows.length} 100`}
                    aria-hidden="true"
                    preserveAspectRatio="none"
                >
                    <path d={path("short")} fill="var(--amber)" />
                    <path d={path("long")} fill="var(--green-139)" />
                    <path
                        d={`M0 50H${rows.length}`}
                        stroke="var(--white)"
                        vectorEffect="non-scaling-stroke"
                    />
                </svg>
                <span aria-hidden="true">↑ Eksik</span>
                <span aria-hidden="true">↓ Fazla</span>
                <i
                    aria-hidden="true"
                    style={{ left: ((index + 0.5) / rows.length) * 100 + "%" }}
                />
                <DragRange
                    label="Karşılaştırma günü"
                    min={0}
                    max={rows.length - 1}
                    value={index}
                    onChange={select}
                    valueText={formatDay("tr", row.date)}
                />
            </div>
            <div className={css.readout} aria-live="polite">
                <span>
                    {formatDay("tr", row.date, "long")} ·{" "}
                    {tr.directions[row.direction]}
                    <br />
                    PTF {energyPrice(row.dayAheadPrice)} · SMF{" "}
                    {energyPrice(row.systemMarginalPrice)}
                </span>
                <b>
                    1 MWh eksik
                    <br />
                    {tl(row.short)}
                </b>
                <strong>
                    1 MWh fazla
                    <br />
                    {tl(row.long)}
                </strong>
                <button type="button" onClick={() => load(row.date, hour)}>
                    Bu saatle hesapla ↑
                </button>
            </div>
            <details>
                <summary>{rows.length} günün tablosu</summary>
                <table aria-label="Günlere göre kayıp">
                    <thead>
                        <tr>
                            <th>Gün</th>
                            <th>1 MWh eksik</th>
                            <th>1 MWh fazla</th>
                        </tr>
                    </thead>
                    <tbody>
                        {rows.map((r) => (
                            <tr key={r.date}>
                                <td>{formatDay("tr", r.date, "short")}</td>
                                <td>{tl(r.short)}</td>
                                <td>{tl(r.long)}</td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </details>
        </>
    );
}

export function History(props: Archive) {
    const ref = useRef<HTMLElement>(null);
    const [near, show] = useState(false);
    useEffect(() => {
        const observer = new IntersectionObserver(
            ([entry]) => {
                if (entry!.isIntersecting) {
                    show(true);
                    observer.disconnect();
                }
            },
            { rootMargin: "600px" },
        );
        observer.observe(ref.current!);
        return () => observer.disconnect();
    }, []);
    return (
        <section ref={ref} className={css.archive}>
            <h3>Eksik mi pahalı, fazla mı?</h3>
            <p>
                {formatDay("tr", period.from, "long")} –{" "}
                {formatDay("tr", period.through, "long")} · Grup dışı net kayıp
            </p>
            {near && <Range {...props} />}
            <a href={source.url}>{source.title}</a>
        </section>
    );
}
