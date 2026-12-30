import type { CSSProperties } from "react";
import { DragRange } from "./drag-range";
import { linearScale } from "./drawing";
import styles from "./instrument.module.css";

type Lane = "high" | "above" | "below" | "low";
type Label = { text: string; lane: Lane; strong?: boolean };
type Part = { id: string; label?: Label };
export type RulerSpan = Part & {
    from: number;
    to: number;
    look: "band" | "charged" | "applied";
};
export type RulerMark = Part & {
    at: number;
    look: "plan" | "stop" | "dot" | "none";
};
type Handle = {
    range?: readonly [number, number];
    at: number;
    name: string;
    step: number;
    label: Label;
    valueText: string;
    onChange: (value: number) => void;
};

const lanes: Lane[] = ["high", "above", "below", "low"];
const at = (place: number) => ({ "--at": place }) as CSSProperties;

export function Ruler({
    domain,
    spans = [],
    marks = [],
    handle,
}: {
    domain: readonly [number, number];
    spans?: readonly RulerSpan[];
    marks?: readonly RulerMark[];
    handle?: Handle;
}) {
    const scale = linearScale(domain, [0, 100]);
    const place = (value: number) =>
        Math.min(100, Math.max(0, Number(scale(value).toFixed(3))));
    const [min, max] = handle?.range ?? domain;
    const labels = [
        ...spans.map(({ id, from, to, label }) => ({
            id,
            label,
            at: (place(from) + place(to)) / 2,
            empty: from >= to,
        })),
        ...marks.map(({ id, at, label }) => ({ id, label, at: place(at) })),
        ...(handle
            ? [{ id: "handle", label: handle.label, at: place(handle.at) }]
            : []),
    ];
    const lane = (name: Lane) => {
        const named = labels.filter(({ label }) => label?.lane === name);
        return (
            named.length > 0 && (
                <div key={name} className={styles.lane} aria-hidden="true">
                    {named.map(({ id, label, at: x, ...rest }) => (
                        <span
                            key={id}
                            className={styles.walk}
                            style={at(x)}
                            data-strong={label!.strong}
                            data-empty={"empty" in rest && rest.empty}
                        >
                            {label!.text}
                        </span>
                    ))}
                </div>
            )
        );
    };
    return (
        <div className={styles.ruler}>
            {lanes.slice(0, 2).map(lane)}
            <div
                className={styles.rail}
                data-slim={!handle}
                style={
                    {
                        "--range-start": `${place(min)}%`,
                        "--range-width": `${place(max) - place(min)}%`,
                    } as CSSProperties
                }
            >
                {spans.map(({ id, from, to, look }) => (
                    <span
                        key={id}
                        aria-hidden="true"
                        className={`${styles.span} ${styles.walk}`}
                        data-look={look}
                        style={
                            {
                                "--from": place(from),
                                "--to": Math.max(place(from), place(to)),
                            } as CSSProperties
                        }
                    >
                        <i className={styles.walk} />
                    </span>
                ))}
                {marks.map(({ id, at: value, look }) => (
                    <i
                        key={id}
                        aria-hidden="true"
                        className={`${styles.mark} ${styles.walk}`}
                        data-look={look}
                        style={at(place(value))}
                    />
                ))}
                {handle && (
                    <>
                        <DragRange
                            label={handle.name}
                            min={min}
                            max={max}
                            step={handle.step}
                            value={handle.at}
                            valueText={handle.valueText}
                            onChange={
                                handle.range
                                    ? (value) =>
                                          handle.onChange(
                                              Number(value.toFixed(6)),
                                          )
                                    : handle.onChange
                            }
                            className={styles.railRange}
                        />
                        <i
                            aria-hidden="true"
                            className={`${styles.handle} ${styles.walk}`}
                            style={at(place(handle.at))}
                        />
                    </>
                )}
            </div>
            {lanes.slice(2).map(lane)}
        </div>
    );
}
