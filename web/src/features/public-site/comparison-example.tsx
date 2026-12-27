"use client";
import { useState } from "react";
import { clock } from "./solar";
import { linePath, linearScale, svgPoints } from "./instruments/drawing";
import styles from "./home.module.css";

import { clearDay as clear } from "./example-day";
const schedule = [0, 0.5, 2.1, 4, 5.9, 7, 7.8, 7.6, 6.7, 5, 2.8, 1.1, 0, 0];
const actual = [0, 0.5, 2.5, 4.6, 6.1, 7.8, 8.1, 7.7, 7.2, 4.9, 3.3, 1.1, 0, 0];
const cloudy = [
    [0, 0.5, 2.2, 3.8, 2.4, 5.8, 7.3, 6.9, 4.3, 4.9, 2.6, 0.9, 0.1, 0],
    [0, 0.6, 2, 4.2, 2.2, 6.1, 6.6, 2.1, 3.8, 5.1, 1.2, 0.8, 0, 0],
    [0, 0.5, 2, 3.6, 3.4, 6.2, 7.6, 7.4, 5.5, 4.6, 2.7, 1, 0, 0],
];
const stop = (values: number[]) =>
    values.map((value, i) => (i >= 7 ? 0 : value));
const cases = [
    [clear, actual, schedule],
    cloudy,
    [stop(clear), stop(actual), schedule],
];
const last = clear.length - 1;
const outage = 2;
const entry = 8;
const horizontal = linearScale([0, last], [0, 100]);
const vertical = linearScale([0, 10], [100, 0]);
const percent = (index: number) => horizontal(index) + "%";
const points = (values: number[]) =>
    values.map((value, index) => [index * 10, vertical(value)] as const);

export function ComparisonExample({ tr }: { tr: boolean }) {
    const [scenario, select] = useState(1);
    const [index, inspect] = useState(7);
    const series = cases[scenario]!;
    const labels = tr
        ? ["Tahmin", "Gerçek üretim", "İlk KGÜP"]
        : ["Forecast", "Actual output", "First schedule"];
    const days = tr
        ? ["Açık gün", "Bulutlu gün", "Arızalı gün"]
        : ["Clear day", "Cloudy day", "Outage"];
    const period = clock((6 + index) * 60) + "–" + clock((7 + index) * 60);
    const format = (value: number) =>
        value.toFixed(1).replace(".", tr ? "," : ".");
    const readings = labels.map(
        (label, i) => [label, series[i]![index]!] as const,
    );
    if (scenario === outage)
        readings.push([
            tr ? "Girişten önceki tahmin" : "Forecast before entry",
            clear[index]!,
        ]);
    return (
        <div className={styles.example} data-nosnippet="">
            <div className={styles.tools}>
                <strong>{tr ? "Örnek santral" : "Example plant"}</strong>
                <div className={styles.choices}>
                    {days.map((day, i) => (
                        <button
                            key={day}
                            type="button"
                            aria-pressed={i === scenario}
                            onClick={() => select(i)}
                        >
                            {day}
                        </button>
                    ))}
                </div>
            </div>
            <div className={styles.analysis}>
                <div className={styles.graph}>
                    <div className={styles.chart}>
                        {[0, 2, 4, 6, 8, 10].map((v) => (
                            <span
                                aria-hidden="true"
                                className={styles.tick}
                                key={v}
                                style={{ bottom: v * 10 + "%" }}
                            >
                                {v}
                            </span>
                        ))}
                        <svg
                            viewBox="0 0 130 100"
                            aria-hidden="true"
                            preserveAspectRatio="none"
                        >
                            <polygon points={svgPoints(points(series[1]!))} />
                            {scenario === outage && (
                                <path
                                    className={styles.before}
                                    d={linePath(points(clear))}
                                />
                            )}
                            {series.map((line, i) => (
                                <polyline
                                    key={labels[i]}
                                    points={svgPoints(points(line))}
                                />
                            ))}
                        </svg>
                        {scenario === outage && (
                            <span
                                className={styles.entry}
                                style={{ left: percent(entry) }}
                            >
                                {tr ? "Arıza girişi" : "Outage entered"}{" "}
                                {clock((6 + entry) * 60)}
                            </span>
                        )}
                        <div
                            className={styles.cursor}
                            style={{ left: percent(index) }}
                        >
                            {series.map((line, i) => (
                                <i
                                    key={labels[i]}
                                    style={{ bottom: line[index]! * 10 + "%" }}
                                />
                            ))}
                        </div>
                        <input
                            type="range"
                            min={0}
                            max={last}
                            value={index}
                            aria-label={
                                tr ? "Karşılaştırma saati" : "Comparison hour"
                            }
                            aria-valuetext={
                                period +
                                ", " +
                                readings
                                    .map(
                                        ([label, value]) =>
                                            label +
                                            " " +
                                            format(value) +
                                            " MWh",
                                    )
                                    .join(", ")
                            }
                            onChange={(e) => inspect(e.target.valueAsNumber)}
                            onPointerMove={(e) => {
                                if (e.pointerType !== "mouse" || e.buttons)
                                    return;
                                const rect =
                                    e.currentTarget.parentElement!.getBoundingClientRect();
                                inspect(
                                    Math.max(
                                        0,
                                        Math.min(
                                            last,
                                            Math.round(
                                                (last *
                                                    (e.clientX - rect.left)) /
                                                    rect.width,
                                            ),
                                        ),
                                    ),
                                );
                            }}
                        />
                    </div>
                    <div className={styles.hours} aria-hidden="true">
                        {clear.map((_, i) => (
                            <span key={i}>
                                {String(6 + i).padStart(2, "0")}
                            </span>
                        ))}
                    </div>
                </div>
                <div className={styles.numbers}>
                    <strong>{period}</strong>
                    <dl>
                        {readings.map(([label, value]) => (
                            <div key={label}>
                                <dt>{label}</dt>
                                <dd>
                                    {format(value)} <small>MWh</small>
                                </dd>
                            </div>
                        ))}
                    </dl>
                </div>
            </div>
            <p>
                {
                    (tr
                        ? [
                              "Üretim gün boyu tahmine yakın kaldı.",
                              "10:00’daki düşüşü öngördük. 13:00’te bulutlar beklediğimizden daha yoğundu.",
                              "13:00’te başlayan arıza 14:00’te girildi; tahmin 13:00’ten itibaren sıfıra indi.",
                          ]
                        : [
                              "Output closely followed the forecast all day.",
                              "We anticipated the dip at 10:00. Cloud cover was heavier than expected at 13:00.",
                              "The outage began at 13:00 and was entered at 14:00; the forecast fell to zero from 13:00.",
                          ])[scenario]
                }
            </p>
        </div>
    );
}
