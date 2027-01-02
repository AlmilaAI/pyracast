"use client";

import { memo, useMemo, useState } from "react";
import type { Language } from "@/i18n/language";
import { formatDay } from "@/lib/format/time";
import type { AccuracyDay } from "@/lib/kgup-accuracy-file";
import { dateLocales } from "./date-locales";
import { Bar } from "./home/icon";
import { useScrub } from "./home/scrub";
import styles from "./kgup-accuracy-days.module.css";

const labels = {
    tr: {
        model: "Model hatası",
        plan: "İlk KGÜP hatası",
        output: "Üretim",
        modelCloser: "Modelimiz daha yakın",
        planCloser: "İlk KGÜP daha yakın",
        tie: "Eşit",
        equal: "Hatalar eşit",
        less: "daha az hata",
        more: "daha çok hata",
        days: "gün",
        plants: "santral",
        plantCount: "Santral",
        choose: "Karşılaştırma günü",
        previous: "Önceki gün",
        next: "Sonraki gün",
        table: "Tüm günler",
        date: "Tarih",
    },
    en: {
        model: "Model error",
        plan: "First KGÜP error",
        output: "Output",
        modelCloser: "Our model closer",
        planCloser: "First KGÜP closer",
        tie: "Equal",
        equal: "Equal errors",
        less: "less error",
        more: "more error",
        days: "days",
        plants: "plants",
        plantCount: "Plants",
        choose: "Comparison day",
        previous: "Previous day",
        next: "Next day",
        table: "All days",
        date: "Date",
    },
};

type Props = { days: AccuracyDay[]; language: Language };

const wholeMwh = (wh: number) => Math.round(wh / 1e6);
const avoidedWh = (day: AccuracyDay) => day.plan_error_wh - day.model_error_wh;

function errorGap(day: AccuracyDay, language: Language) {
    const copy = labels[language];
    const lead = avoidedWh(day);
    if (!lead) return copy.equal;
    // Keep the difference consistent with the two displayed errors, even when they round alike.
    const gap = Math.abs(
        wholeMwh(day.plan_error_wh) - wholeMwh(day.model_error_wh),
    );
    const amount = gap ? gap.toLocaleString(language) : "<1";
    return `${amount} MWh ${lead > 0 ? copy.less : copy.more}`;
}

type ChartProps = Props & { label: string };

function dayScale(days: AccuracyDay[]) {
    const leads = days.map((day) => avoidedWh(day) / 1e6);
    const peakMwh = Math.max(1, ...leads.map(Math.abs));
    const increment = 10 ** Math.floor(Math.log10(peakMwh));
    return { leads, limit: Math.ceil(peakMwh / increment) * increment };
}

const DayPlot = memo(function DayPlot({
    days,
    language,
    label,
    scale: { leads, limit },
}: ChartProps & { scale: ReturnType<typeof dayScale> }) {
    const copy = labels[language];
    const above = leads.filter((value) => value > 0).length;
    const below = leads.filter((value) => value < 0).length;
    const ties = days.length - above - below;
    const count = (n: number) =>
        `${n} ${language === "en" && n === 1 ? "day" : copy.days}`;
    const month = new Intl.DateTimeFormat(dateLocales[language], {
        month: "short",
        timeZone: "UTC",
    });
    const months = Map.groupBy(days, (row) => row.day.slice(0, 7));
    const bars = (side: number) =>
        leads
            .map((lead, index) => {
                if (Math.sign(lead) !== side) return "";
                const x = index + 0.5;
                if (!lead) return `M${x} -1v2`;
                return `M${x} 0v${((-100 * lead) / limit).toFixed(3)}`;
            })
            .join("");
    return (
        <>
            <div className={styles.legend}>
                <span>
                    <b>↑ {count(above)}</b> {copy.modelCloser}
                </span>
                <span>
                    <b>↓ {count(below)}</b> {copy.planCloser}
                </span>
                {ties > 0 && (
                    <span>
                        <b>{count(ties)}</b> {copy.tie}
                    </span>
                )}
            </div>
            <div className={styles.axis} aria-hidden="true">
                <span>{limit.toLocaleString(language)}</span>
                <span>0</span>
                <span>{limit.toLocaleString(language)}</span>
            </div>
            <div className={styles.months} aria-hidden="true">
                {Array.from(months, ([key, rows]) => (
                    <span key={key} style={{ flexGrow: rows.length }}>
                        {month.format(new Date(rows[0]!.day))}
                    </span>
                ))}
            </div>
            <svg
                className={styles.plot}
                viewBox={`0 -100 ${days.length} 200`}
                preserveAspectRatio="none"
                role="img"
                aria-label={label}
            >
                <path
                    d={`M0 0H${days.length}`}
                    stroke="currentColor"
                    vectorEffect="non-scaling-stroke"
                />
                <path d={bars(1)} stroke="var(--model)" strokeWidth=".8" />
                <path d={bars(-1)} stroke="var(--plan)" strokeWidth=".8" />
                {ties > 0 && (
                    <path d={bars(0)} stroke="var(--ink)" strokeWidth=".8" />
                )}
            </svg>
        </>
    );
});

const DayTable = memo(function DayTable({ days, language }: Props) {
    const copy = labels[language];
    const format = new Intl.NumberFormat(language);
    const mwh = (wh: number) => format.format(wholeMwh(wh));
    return (
        <details className={styles.list}>
            <summary>
                {copy.table} ({days.length})
            </summary>
            <table>
                <caption>{copy.table}, MWh</caption>
                <thead>
                    <tr>
                        <th scope="col">{copy.date}</th>
                        <th scope="col">{copy.plantCount}</th>
                        <th scope="col">{copy.output}</th>
                        <th scope="col">{copy.model}</th>
                        <th scope="col">{copy.plan}</th>
                    </tr>
                </thead>
                <tbody>
                    {days.map((row) => (
                        <tr key={row.day}>
                            <th scope="row">
                                {formatDay(language, row.day, "short")}
                            </th>
                            <td>{row.plants}</td>
                            <td>{mwh(row.output_wh)}</td>
                            <td>{mwh(row.model_error_wh)}</td>
                            <td>{mwh(row.plan_error_wh)}</td>
                        </tr>
                    ))}
                </tbody>
            </table>
        </details>
    );
});

export function AccuracyDays({ days, language, label }: ChartProps) {
    const copy = labels[language];
    const last = days.length - 1;
    const [index, select] = useState(() =>
        days.reduce(
            (best, day, i) =>
                avoidedWh(day) > avoidedWh(days[best]!) ? i : best,
            0,
        ),
    );
    const selectAt = (share: number) =>
        select(Math.min(last, Math.max(0, Math.floor(share * days.length))));
    const scrub = useScrub(selectAt);
    const scale = useMemo(() => dayScale(days), [days]);
    const lead = scale.leads[index]!;
    const barHeight = (50 * Math.abs(lead)) / scale.limit;
    const day = days[index]!;
    const date = formatDay(language, day.day, "long");
    const mwh = (wh: number) => wholeMwh(wh).toLocaleString(language);
    const gap = errorGap(day, language);
    const model = mwh(day.model_error_wh);
    const plan = mwh(day.plan_error_wh);
    const largest = Math.max(day.model_error_wh, day.plan_error_wh);
    return (
        <div className={styles.days}>
            <div className={styles.field}>
                <DayPlot
                    days={days}
                    language={language}
                    label={label}
                    scale={scale}
                />
                <div
                    className={styles.control}
                    {...scrub}
                    onMouseMove={(event) => {
                        if (event.buttons) return;
                        const box = event.currentTarget.getBoundingClientRect();
                        selectAt((event.clientX - box.left) / box.width);
                    }}
                >
                    <span
                        className={styles.cursor}
                        style={{
                            background: `linear-gradient(var(--ink) calc(50% - ${barHeight}% - 2px), transparent 0 50%, var(--ink) 0)`,
                            scale: lead < 0 ? "1 -1" : undefined,
                            left: `${(100 * (index + 0.5)) / days.length}%`,
                        }}
                    />
                    <input
                        type="range"
                        aria-label={copy.choose}
                        min={0}
                        max={last}
                        value={index}
                        aria-valuetext={`${date}, ${copy.model} ${model} MWh, ${copy.plan} ${plan} MWh, ${gap}`}
                        onChange={(event) =>
                            select(event.currentTarget.valueAsNumber)
                        }
                    />
                </div>
            </div>
            <div className={styles.reading}>
                <div className={styles.date}>
                    <button
                        type="button"
                        aria-label={copy.previous}
                        disabled={!index}
                        onClick={() => select(index - 1)}
                    >
                        ←
                    </button>
                    <time dateTime={day.day}>{date}</time>
                    <button
                        type="button"
                        aria-label={copy.next}
                        disabled={index === last}
                        onClick={() => select(index + 1)}
                    >
                        →
                    </button>
                </div>
                <div aria-live="polite" aria-atomic="true">
                    <p>
                        {day.plants} {copy.plants} · {copy.output}{" "}
                        {mwh(day.output_wh)} MWh
                    </p>
                    <div className={styles.model}>
                        {copy.model} <b>{model} MWh</b>
                        <Bar value={day.model_error_wh} of={largest} />
                    </div>
                    <div className={styles.plan}>
                        {copy.plan} <b>{plan} MWh</b>
                        <Bar value={day.plan_error_wh} of={largest} />
                    </div>
                    <strong className={styles.gap}>{gap}</strong>
                </div>
            </div>
            <DayTable days={days} language={language} />
        </div>
    );
}
