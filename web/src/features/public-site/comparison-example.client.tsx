"use client";

import { type ReactNode, useRef, useState } from "react";
import { DragRange } from "./instruments/drag-range";
import { SettleWash, useSettleWash } from "./settle-wash";

export type ScenarioView = Readonly<{
    tab: string;
    chart: ReactNode;
    caption: ReactNode;
    hours: readonly {
        period: string;
        valueText: string;
        washValue: number;
        washIndex: number;
        rows: readonly (readonly [string, string, string])[];
    }[];
}>;

export function ComparisonClient({
    className,
    badge,
    groupLabel,
    rule,
    yAxis,
    xAxis,
    sliderLabel,
    hint,
    initialIndex,
    scenarios,
}: {
    className?: string;
    badge: string;
    groupLabel: string;
    rule: ReactNode;
    yAxis: ReactNode;
    xAxis: ReactNode;
    sliderLabel: string;
    hint: string;
    initialIndex: number;
    scenarios: readonly ScenarioView[];
}) {
    const [scenario, select] = useState(1);
    const [hour, setHour] = useState<number>(initialIndex);
    const view = scenarios[scenario]!;
    const count = view.hours.length;
    const selected = view.hours[hour]!;
    const current = selected.washValue;

    const baseRef = useRef<number | undefined>(undefined);
    const { wash, trigger, clear: clearWash, cancel } = useSettleWash();

    function flash(next: number, prev: number) {
        const b = baseRef.current ?? prev;
        baseRef.current = undefined;
        if (Math.abs(next - b) >= 0.05) trigger();
    }

    return (
        <div className={className} data-nosnippet="">
            <div>
                <b>{badge}</b>
                <div role="group" aria-label={groupLabel}>
                    {scenarios.map((item, id) => (
                        <button
                            key={item.tab}
                            type="button"
                            aria-pressed={id === scenario}
                            onClick={() => {
                                select(id);
                                flash(
                                    scenarios[id]!.hours[hour]!.washValue,
                                    current,
                                );
                            }}
                        >
                            {item.tab}
                        </button>
                    ))}
                </div>
            </div>

            {rule}

            <section>
                <figure>
                    <div>
                        {yAxis}
                        <u
                            aria-hidden="true"
                            style={{
                                left: `${(hour / count) * 100}%`,
                                width: `${100 / count}%`,
                            }}
                        />
                        {view.chart}
                    </div>

                    {xAxis}

                    <DragRange
                        name="comparisonHour"
                        label={sliderLabel}
                        min={0}
                        max={count - 1}
                        value={hour}
                        valueText={selected.valueText}
                        onChange={setHour}
                        onStart={() => {
                            baseRef.current ??= current;
                            cancel();
                        }}
                        onCancel={() => {
                            baseRef.current = undefined;
                        }}
                        onCommit={(committed) => {
                            setHour(committed);
                            flash(view.hours[committed]!.washValue, current);
                        }}
                    />

                    <p>{hint}</p>
                </figure>

                <div>
                    <strong>{selected.period}</strong>
                    <dl>
                        {selected.rows.map(([kind, label, val], i) => (
                            <div key={label}>
                                <dt data-k={kind}>{label}</dt>
                                <dd className="solar-figure-wrap">
                                    {i === selected.washIndex && (
                                        <SettleWash
                                            wash={wash}
                                            onClear={clearWash}
                                        />
                                    )}
                                    <span className="figure">
                                        {val} <small>MWh</small>
                                    </span>
                                </dd>
                            </div>
                        ))}
                    </dl>
                </div>
            </section>

            {view.caption}
        </div>
    );
}
