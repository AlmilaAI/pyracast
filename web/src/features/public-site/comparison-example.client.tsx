"use client";

import { type ReactNode, useRef, useState } from "react";
import { DragRange } from "./instruments/drag-range";
import { SettleWash, useSettleWash } from "./settle-wash";

export type ScenarioView = Readonly<{
    tab: string;
    chart: ReactNode;
    legend: ReactNode;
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
    const [hour, setHour] = useState<number | null>(null);
    const view = scenarios[scenario]!;
    const count = view.hours.length;
    const selected = hour === null ? null : view.hours[hour]!;
    const current = selected?.washValue ?? null;

    const baseRef = useRef<number | undefined>(undefined);
    const { wash, trigger, clear: clearWash, cancel } = useSettleWash();

    function flash(next: number, prev: number | null) {
        const b = baseRef.current ?? prev ?? -1;
        baseRef.current = undefined;
        if (b < 0 || Math.abs(next - b) >= 0.05) trigger();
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
                                if (hour !== null)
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
                        {hour !== null && (
                            <u
                                aria-hidden="true"
                                style={{
                                    left: `${(hour / count) * 100}%`,
                                    width: `${100 / count}%`,
                                }}
                            />
                        )}
                        {view.chart}
                    </div>

                    {xAxis}

                    <DragRange
                        name="comparisonHour"
                        label={sliderLabel}
                        min={0}
                        max={count - 1}
                        value={hour ?? initialIndex}
                        valueText={selected?.valueText ?? hint}
                        onChange={setHour}
                        onStart={() => {
                            baseRef.current ??= current ?? -1;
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
                    {selected ? (
                        <>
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
                        </>
                    ) : (
                        view.legend
                    )}
                </div>
            </section>

            {view.caption}
        </div>
    );
}
