import type { CSSProperties } from "react";
import { decimal, energy } from "@/lib/content/figures";
import { linearScale } from "../drawing";
import { DragRange } from "../drag-range";
import kit from "../instrument.module.css";
import { share } from "../money-scale";
import { Ridge } from "../ridge";
import type { View } from "./model";
import { amountOf } from "./texts";
import styles from "./page.module.css";

const vars = (values: Record<string, number>) => values as CSSProperties;
// The sun is a disc: the plot ends half its width before the edge.
const margin = 6;

function Flag({
    look,
    name,
    at,
    sun,
    free,
    gap,
}: {
    look: "sale" | "plan";
    name: string;
    at: number;
    sun: number;
    // The part of the distance that costs nothing.
    free: number;
    gap: string;
}) {
    const short = sun <= at;
    const edge = short ? at - free : at + free;
    const from = short ? sun : edge;
    const to = Math.max(from, short ? edge : sun);
    // How often the words fit into the distance on a phone.
    const room = (Math.abs(sun - at) * 3.3) / (gap.length * 7.2 + 10);
    const span = (look: string, from: number, to: number) => (
        <span
            className={`${kit.span} ${kit.walk}`}
            data-look={look}
            style={vars({ "--from": from, "--to": to })}
        >
            <i className={kit.walk} />
        </span>
    );
    return (
        <div
            className={styles.flag}
            data-look={look}
            style={vars({ "--at": at })}
        >
            <i className={`${styles.pole} ${kit.walk}`} />
            {free > 0 && span("band", at - free, at + free)}
            {span("charged", from, to)}
            <span
                className={`${styles.name} ${kit.walk}`}
                data-side={short ? "right" : "left"}
            >
                {name}
            </span>
            <span
                className={styles.gap}
                data-side={short ? "left" : "right"}
                data-room={
                    to <= from || room < 0.5
                        ? "none"
                        : room < 1
                          ? "some"
                          : "wide"
                }
            >
                {gap}
            </span>
        </div>
    );
}

function Slope({
    side,
    at,
    cost,
}: {
    side: "short" | "long";
    at: number;
    cost: number;
}) {
    return (
        <i
            className={`${styles.slope} ${kit.walk}`}
            data-side={side}
            style={vars({ "--at": at, "--cost": Number(cost.toFixed(4)) })}
        />
    );
}

export function Scene({
    view,
    move,
}: {
    view: View;
    move: (producedMwh: number) => void;
}) {
    const { read, rules, settlement, charge, seller, priced, frame, unit } =
        view;
    const { low, high, moneyTop } = frame;
    const { producedMwh, soldMwh, planMwh } = read;
    const place = linearScale([low, high], [margin, 100 - margin]);
    const at = (mwh: number) =>
        Number(Math.min(100, Math.max(0, place(mwh))).toFixed(3));
    const sun = at(producedMwh);
    const width = (mwh: number) =>
        Number((place(low + mwh) - margin).toFixed(3));
    const limit = settlement.inGroup ? rules.groupLimit.value : 0;
    // A slope as tall as its loss over the whole width of the drawing.
    const whole = ((high - low) / (100 - 2 * margin)) * 100;
    const paid = (amount: number | null) =>
        vars({
            "--paid": Number((100 * share(amount ?? 0, moneyTop)).toFixed(2)),
        });
    const step = Number(((high - low) / 60).toPrecision(1));
    return (
        <div
            className={styles.scene}
            data-stale={view.stale}
            style={vars({ "--at": sun })}
        >
            <div className={styles.sky} aria-hidden="true">
                <Ridge className={styles.ridge} />
                <i className={`${styles.glow} ${kit.walk}`} />
                <i className={`${styles.ray} ${kit.walk}`} />
                {sun > 18 && <span data-way="short">← eksik</span>}
                {sun < 82 && <span data-way="long">fazla →</span>}
                {seller && (
                    <Flag
                        look="sale"
                        name={`Satış ${decimal(soldMwh)}`}
                        at={at(soldMwh)}
                        sun={sun}
                        free={0}
                        gap={`${energy(settlement.absImbalanceMwh)} ${producedMwh < soldMwh ? "eksik" : "fazla"}`}
                    />
                )}
                {charge && (
                    <Flag
                        look="plan"
                        name={`Plan ${decimal(planMwh)}`}
                        at={at(planMwh)}
                        sun={sun}
                        free={width(charge.toleranceMwh)}
                        gap={`${decimal(charge.beyondToleranceMwh)} ücretli`}
                    />
                )}
                <span
                    className={`${styles.made} ${kit.walk}`}
                    data-side={sun > 50 ? "left" : "right"}
                >
                    Üretim {energy(producedMwh)}
                </span>
                <i className={`${kit.handle} ${kit.walk} ${styles.sun}`} />
            </div>
            <div className={styles.ground} aria-hidden="true">
                {seller && priced && (
                    <>
                        {unit.short !== null && (
                            <Slope
                                side="short"
                                at={at(soldMwh * (1 - limit))}
                                cost={(unit.short * whole) / moneyTop}
                            />
                        )}
                        {unit.long !== null && (
                            <Slope
                                side="long"
                                at={at(soldMwh / (1 - limit))}
                                cost={
                                    (unit.long * (1 - limit) * whole) / moneyTop
                                }
                            />
                        )}
                    </>
                )}
                <div className={styles.scale}>
                    {[0, 1, 2].map((half) => (
                        <span key={half}>
                            {decimal((moneyTop * half) / 2)}
                            {half === 2 && " TL"}
                        </span>
                    ))}
                </div>
                <div className={`${styles.bars} ${kit.walk}`}>
                    {seller && (
                        <span data-look="loss" style={paid(view.loss)}>
                            <i className={kit.hang} />
                        </span>
                    )}
                    <span data-look="cost" style={paid(view.cost)}>
                        <i className={kit.hang} />
                    </span>
                </div>
                <div
                    className={styles.amounts}
                    data-side={sun > 50 ? "left" : "right"}
                    data-tight={Math.abs(sun - 50) < 12}
                >
                    {seller && (
                        <span className={styles.key} data-look="loss">
                            <small>
                                Dengesizlik
                                {view.unconfirmed.hour && " (kesinleşmedi)"}
                            </small>{" "}
                            {amountOf(view.loss)}
                        </span>
                    )}
                    <span className={styles.key} data-look="cost">
                        <small>KÜPST</small> {amountOf(view.cost)}
                    </span>
                </div>
            </div>
            <DragRange
                label="Üretimi sürükleyin"
                min={low}
                max={high}
                step={step}
                value={producedMwh}
                valueText={`${energy(producedMwh)}${seller ? `, dengesizlik ${amountOf(view.loss)}` : ""}, KÜPST ${amountOf(view.cost)}`}
                onChange={move}
                className={styles.sunRange}
            />
        </div>
    );
}
