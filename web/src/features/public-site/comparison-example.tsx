"use client";
import { useState } from "react";
import styles from "./home.module.css";
import { clock } from "./solar";

const clear = [
    0, 0, 0, 0, 0, 0, 0, 0.6, 2.3, 4.4, 6.3, 7.6, 8.2, 8, 7, 5.2, 3.1, 1.2, 0.1,
    0, 0, 0, 0, 0,
];
export function ComparisonExample({ tr }: { tr: boolean }) {
    const [scenario, select] = useState(1);
    const [hour, inspect] = useState(13);
    const forecast = clear.map((value, i) =>
        scenario === 2 && i >= 13 ? 0 : value,
    );
    const actual = forecast.map((value, i) =>
        scenario === 1 && i === 13 ? 2.1 : value * (1 + Math.sin(i) * 0.06),
    );
    const series = [forecast, actual, clear.map((value) => value * 0.92)];
    const labels = tr
        ? ["Tahmin", "Gerçek üretim", "İlk KGÜP"]
        : ["Forecast", "Actual output", "First schedule"];
    const days = tr
        ? ["Açık gün", "Bulutlu gün", "Arızalı gün"]
        : ["Clear day", "Cloudy day", "Outage"];
    return (
        <div className={styles.example} data-nosnippet="">
            <h3>{tr ? "Örnek santral" : "Example plant"}</h3>
            <div className={styles.choices}>
                {days.map((title, i) => (
                    <button
                        key={title}
                        type="button"
                        aria-pressed={scenario === i}
                        onClick={() => {
                            select(i);
                            inspect(13);
                        }}
                    >
                        {title}
                    </button>
                ))}
            </div>
            <div className={styles.chart}>
                <svg
                    viewBox="0 0 240 100"
                    preserveAspectRatio="none"
                    aria-hidden="true"
                >
                    {series.map((line, index) => (
                        <polyline
                            key={labels[index]}
                            points={line
                                .map(
                                    (v, i) =>
                                        i * 10 +
                                        5 +
                                        "," +
                                        (100 - v * 10).toFixed(1),
                                )
                                .join(" ")}
                        />
                    ))}
                </svg>
                <div
                    className={styles.cursor}
                    style={{ left: ((hour + 0.5) / 24) * 100 + "%" }}
                />
                <input
                    type="range"
                    min={0}
                    max={23}
                    value={hour}
                    aria-label={tr ? "Karşılaştırma saati" : "Comparison hour"}
                    aria-valuetext={clock(hour * 60)}
                    onChange={(e) => inspect(e.target.valueAsNumber)}
                />
            </div>
            <div className={styles.hours}>
                <span>00</span>
                <span>06</span>
                <span>12</span>
                <span>18</span>
                <span>24</span>
            </div>
            <strong className={styles.period}>
                {clock(hour * 60)}–{clock((hour + 1) * 60)}
            </strong>
            <dl>
                {labels.map((title, i) => (
                    <div key={title}>
                        <dt>{title}</dt>
                        <dd>
                            {series[i]![hour]!.toFixed(1).replace(
                                ".",
                                tr ? "," : ".",
                            )}{" "}
                            MWh
                        </dd>
                    </div>
                ))}
            </dl>
            <p>
                {
                    [
                        tr
                            ? "Üretim gün boyu tahmine yakın kaldı."
                            : "Output tracked the forecast throughout the day.",
                        tr
                            ? "Saat 13.00’te beklenmeyen bulutlar üretimi düşürdü."
                            : "Unexpected cloud cut output at 13:00.",
                        tr
                            ? "Saat 13.00’te başlayan duruş girilince tahmin sıfıra indi."
                            : "After the outage was logged, the forecast fell to zero from 13:00.",
                    ][scenario]
                }
            </p>
        </div>
    );
}
