import { methodologyPath } from "@/lib/methodology-metadata";
import {
    ComparisonClient,
    type ScenarioView,
} from "./comparison-example.client";
import { clearDay as clear } from "./example-day";
import { clock } from "./solar";
import styles from "./comparison-example.module.css";

const schedule = [0, 0.5, 2.1, 4, 5.9, 7, 7.8, 7.6, 6.7, 5, 2.8, 1.1, 0, 0];
const actual = [0, 0.5, 2.5, 4.6, 6.1, 7.8, 8.1, 7.7, 7.2, 4.9, 3.3, 1.1, 0, 0];
const cloudy = [
    [0, 0.5, 2.2, 3.8, 2.4, 5.8, 7.3, 6.9, 4.3, 4.9, 2.6, 0.9, 0.1, 0],
    [0, 0.6, 2, 4.2, 2.2, 6.1, 6.6, 2.1, 3.8, 5.1, 1.2, 0.8, 0, 0],
    [0, 0.5, 2, 3.6, 3.4, 6.2, 7.6, 7.4, 5.5, 4.6, 2.7, 1, 0, 0],
] as const;

const stop = (from: number, values: readonly number[]) =>
    values.map((v, i) => (i >= from ? 0 : v));

const actualOut = stop(7, actual);
const forecastAfter = stop(9, clear);
const cases = [
    [clear, actual, schedule],
    cloudy,
    [forecastAfter, actualOut, schedule],
] as const;

const Y_TICKS = [10, 5, 0] as const;
const X_TICKS = ["06", "08", "10", "12", "14", "16", "18", "20"] as const;
const count = clear.length;
const pct = (x: number) => `${((x / count) * 100).toFixed(2)}%`;
const fmt = (v: number, tr: boolean) =>
    v.toFixed(1).replace(".", tr ? "," : ".");

function step(vals: readonly number[], from = 0, to = vals.length): string {
    return vals
        .slice(from, to)
        .map(
            (v, k) =>
                `${k ? "L" : "M"}${(from + k) * 10},${100 - v * 10}H${(from + k + 1) * 10}`,
        )
        .join("");
}

const COPY = {
    en: {
        badge: "Illustrative data · 10 MW",
        rule: "We compare your schedule only with a forecast made before 15:30 the day before.",
        link: "How we measure forecasts",
        group: "Example day",
        tabs: ["Clear day", "Cloudy day", "Outage"] as const,
        series: ["Forecast", "Actual output", "First schedule"] as const,
        outageSeries: [
            "Forecast before entry",
            "Forecast after entry",
        ] as const,
        hint: "Drag to see each hour",
        slider: "Comparison hour",
        captions: [
            "Forecast and output stay close all day.",
            "The 10:00 dip is in the forecast. At 13:00 cloud is heavier than expected, and output is 4.8 MWh below forecast.",
            "The outage began at 13:00 and was entered at 14:10. The schedule can be corrected from the 15:00 hour, intraday sales from the 16:00 hour.",
        ] as const,
        condition: "Unless TEİAŞ has issued an instruction or restriction.",
        gates: [
            "Outage 13:00",
            "Entered 14:10",
            "15:00 schedule",
            "16:00 intraday",
        ] as const,
    },
    tr: {
        badge: "Temsili veri · 10 MW",
        rule: "KGÜP'ünüzle yalnızca bir önceki gün 15:30'dan önceki tahmini karşılaştırırız.",
        link: "",
        group: "Örnek gün seçimi",
        tabs: ["Açık gün", "Bulutlu gün", "Arızalı gün"] as const,
        series: ["Tahmin", "Gerçek üretim", "İlk KGÜP"] as const,
        outageSeries: [
            "Girişten önceki tahmin",
            "Girişten sonraki tahmin",
        ] as const,
        hint: "Saatleri görmek için sürükleyin",
        slider: "Karşılaştırma saati",
        captions: [
            "Tahmin ile üretim gün boyu birbirine yakın.",
            "10:00'daki düşüş tahminde var. 13:00'te bulut beklenenden yoğun; üretim tahminin 4,8 MWh altında.",
            "Arıza 13:00'te başladı, 14:10'da girildi. KGÜP 15:00 saatinden, gün içi satış 16:00 saatinden itibaren düzeltilebilir.",
        ] as const,
        condition: "TEİAŞ talimatı veya kısıtı yoksa.",
        gates: [
            "Arıza 13:00",
            "Giriş 14:10",
            "15:00 KGÜP",
            "16:00 gün içi",
        ] as const,
    },
} as const;

function buildScenarios(tr: boolean): readonly ScenarioView[] {
    const c = tr ? COPY.tr : COPY.en;
    return ([0, 1, 2] as const).map((id) => {
        const [f, a, s] = cases[id];
        const acStep = step(a);
        const fcStep =
            id === 2 ? `${step(clear, 0, 9)}V100H${count * 10}` : step(f);

        const marks =
            id === 1
                ? ([
                      [pct(4.5), "58%", "10:00"],
                      [pct(7.5), "14%", "13:00"],
                  ] as const)
                : id === 2
                  ? ([
                        [pct(7), "5%", c.gates[0]],
                        [pct(8 + 10 / 60), "26%", c.gates[1]],
                        [pct(9), "47%", c.gates[2]],
                        [pct(10), "68%", c.gates[3]],
                    ] as const)
                  : [];

        const legendRows =
            id === 2
                ? ([
                      ["b", c.outageSeries[0]],
                      ["f", c.outageSeries[1]],
                      ["a", c.series[1]],
                      ["s", c.series[2]],
                  ] as const)
                : ([
                      ["f", c.series[0]],
                      ["a", c.series[1]],
                      ["s", c.series[2]],
                  ] as const);

        const hours = Array.from({ length: count }, (_, h) => {
            const period = `${clock((6 + h) * 60)}–${clock((7 + h) * 60)}`;
            const rawRows: (readonly [string, string, number])[] =
                id === 2
                    ? [
                          ["b", c.outageSeries[0], clear[h]!],
                          ...(h >= 9
                              ? ([["f", c.outageSeries[1], 0]] as const)
                              : []),
                          ["a", c.series[1], actualOut[h]!],
                          ["s", c.series[2], schedule[h]!],
                      ]
                    : [
                          ["f", c.series[0], f[h]!],
                          ["a", c.series[1], a[h]!],
                          ["s", c.series[2], s[h]!],
                      ];
            const rows = rawRows.map(
                ([k, label, val]) => [k, label, fmt(val, tr)] as const,
            );
            return {
                period,
                valueText: `${period}, ${rows
                    .map(([, label, val]) => `${label} ${val} MWh`)
                    .join(", ")}`,
                washValue: f[h]!,
                washIndex: id === 2 && h >= 9 ? 1 : 0,
                rows,
            };
        });

        return {
            tab: c.tabs[id],
            chart: (
                <>
                    <svg
                        viewBox={`0 0 ${count * 10} 100`}
                        aria-hidden="true"
                        preserveAspectRatio="none"
                    >
                        <path
                            d={`${acStep}V100H0Z`}
                            fill="var(--amber-329-a20)"
                        />
                        <path
                            d={step(s)}
                            fill="none"
                            stroke="var(--forest)"
                            strokeWidth="2"
                            strokeDasharray="6 4"
                            vectorEffect="non-scaling-stroke"
                        />
                        <path
                            d={acStep}
                            fill="none"
                            stroke="var(--amber-684)"
                            strokeWidth="3.2"
                            vectorEffect="non-scaling-stroke"
                        />
                        <path
                            d={fcStep}
                            fill="none"
                            stroke="var(--teal-729)"
                            strokeWidth="2.5"
                            vectorEffect="non-scaling-stroke"
                        />
                        {id === 2 && (
                            <path
                                d={step(clear, 7)}
                                fill="none"
                                stroke="var(--teal-729)"
                                strokeWidth="2"
                                strokeDasharray="2.5 4"
                                vectorEffect="non-scaling-stroke"
                            />
                        )}
                    </svg>
                    {marks.map(([left, top, text]) => (
                        <i key={text} aria-hidden="true" style={{ left, top }}>
                            {text}
                        </i>
                    ))}
                </>
            ),
            legend: (
                <>
                    {legendRows.map(([kind, label]) => (
                        <span key={label} data-k={kind}>
                            {label}
                        </span>
                    ))}
                    <p>{c.hint}</p>
                </>
            ),
            caption: (
                <p>
                    {c.captions[id]}
                    {id === 2 && <> {c.condition}</>}
                </p>
            ),
            hours,
        };
    });
}

export function ComparisonExample({ tr }: { tr: boolean }) {
    const c = tr ? COPY.tr : COPY.en;
    return (
        <ComparisonClient
            className={styles.c}
            badge={c.badge}
            groupLabel={c.group}
            rule={
                <small>
                    <span>{c.rule}</span>
                    {c.link && <a href={methodologyPath}>{c.link}</a>}
                </small>
            }
            yAxis={
                <em aria-hidden="true">
                    {Y_TICKS.map((v) => (
                        <span key={v}>{v}</span>
                    ))}
                </em>
            }
            xAxis={
                <figcaption aria-hidden="true">
                    {X_TICKS.map((h) => (
                        <span key={h}>{h}</span>
                    ))}
                </figcaption>
            }
            sliderLabel={c.slider}
            hint={c.hint}
            scenarios={buildScenarios(tr)}
        />
    );
}
