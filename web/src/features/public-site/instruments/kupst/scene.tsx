import type { CSSProperties } from "react";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import { decimal, money } from "@/lib/content/figures";
import { linearScale } from "../drawing";
import { DragRange } from "../drag-range";
import kit from "../instrument.module.css";
import { share } from "../money-scale";
import { firstHour, forecastCentre, lastHour, type View } from "./model";
import type { Column } from "./model";
import styles from "./page.module.css";

const vars = (values: Record<string, number>) => values as CSSProperties;
const skyPlace = linearScale([firstHour, lastHour], [5, 95]);

const outline =
    "M-43 51a14 14 0 0 1-1-28 19 19 0 0 1 19-14 24 24 0 0 1 39 0 18 18 0 0 1 26 13 15 15 0 1 1 2 29Z";

function Ghost({ centre, seen }: { centre: number; seen: boolean }) {
    return (
        <svg
            className={`${styles.ghost} ${kit.walk}`}
            style={{ left: skyPlace(centre) + "%" }}
            data-seen={seen}
            viewBox="-62 -6 124 60"
        >
            <path d={outline} />
            <text y="31" textAnchor="middle">
                Planda
            </text>
        </svg>
    );
}

function Sky({ view, move }: { view: View; move: (centre: number) => void }) {
    const { cloud } = view.example;
    const { mode, centre } = cloud;
    const example = view.show === "example";
    const hour = Math.round(centre);
    return (
        <div className={styles.sky}>
            <svg
                className={styles.ridge}
                viewBox="0 0 800 210"
                preserveAspectRatio="none"
                aria-hidden="true"
            >
                <path d="M0 122l64 -24 37 27 79 -43 70 42 104 -74 29 19 68 -24 27 8 35 -17 52 31 32 12 34 5 87 -38 62 30 20 -4v138H0Z" />
            </svg>
            <span className={styles.sun} aria-hidden="true" />
            {example && (
                <DragRange
                    label="Bulutu sürükleyin"
                    min={firstHour}
                    max={lastHour}
                    step={0.1}
                    value={centre}
                    valueText={`Saat ${hour}, ${money(view.charge.amount)}`}
                    onChange={move}
                    className={styles.cloudRange}
                />
            )}
            <div aria-hidden="true" className={styles.clouds}>
                <Ghost
                    centre={forecastCentre}
                    seen={example && mode === "late"}
                />
                <Ghost centre={centre} seen={example && mode === "absent"} />
                <div
                    className={`${styles.cloud} ${kit.walk}`}
                    style={vars({
                        "--at": skyPlace(centre),
                        "--from": skyPlace(forecastCentre),
                    })}
                    data-mode={mode}
                    data-seen={example}
                >
                    <i className={styles.shade} />
                    <svg viewBox="-62 -6 124 60">
                        <defs>
                            <linearGradient id="vapour" x2="0" y2="1">
                                <stop stopColor="var(--white)" />
                                <stop
                                    offset=".5"
                                    stopColor="var(--neutral-33)"
                                />
                                <stop offset="1" stopColor="var(--green-247)" />
                            </linearGradient>
                        </defs>
                        <path d={outline} fill="url(#vapour)" />
                    </svg>
                    <i className={kit.handle} />
                </div>
            </div>
        </div>
    );
}

function Energy({ charge, top }: { charge: Column["charge"]; top: number }) {
    const place = (mwh: number) =>
        Number((100 * (1 - share(mwh, top))).toFixed(2));
    const plan = charge?.planMwh ?? 0;
    const free = charge?.toleranceMwh ?? 0;
    const made = charge?.producedMwh ?? 0;
    const over = made > plan + free;
    const short = made < plan - free;
    const solid = over ? plan + free : made;
    const charged = short ? plan - free : solid;
    return (
        <span
            className={styles.energy}
            style={vars({
                "--made": place(solid),
                "--charged": place(over ? made : charged),
                "--plan": place(plan),
                "--free": (200 * free) / top,
            })}
        >
            <i className={`${styles.charged} ${kit.walk}`} />
            <i className={`${styles.made} ${kit.walk}`} />
            <i
                className={`${styles.free} ${kit.walk}`}
                data-seen={!!charge && plan > 0}
            />
            <i
                className={`${styles.plan} ${kit.walk}`}
                data-seen={!!charge && plan > 0}
            />
        </span>
    );
}

// Neighbours are whole lira so that their labels fit side by side.
const barText = (amount: number, exact: boolean) =>
    amount < 1 || (exact && amount < 100)
        ? amount.toFixed(2).replace(".", ",")
        : decimal(Math.round(amount));

export function Scene({
    view,
    move,
    select,
}: {
    view: View;
    move: (centre: number) => void;
    select: (hour: number) => void;
}) {
    const { columns, frame, picked, priced, whole } = view;
    const Cell = useClientEnabled() ? "button" : "div";
    const dense = columns.length > 12;
    return (
        <div
            className={styles.scene}
            data-stale={view.stale}
            data-dense={dense}
            data-lone={view.show === "own"}
        >
            <Sky view={view} move={move} />
            <div className={styles.columns}>
                <div className={styles.scale} aria-hidden="true">
                    <b>KÜPST</b>
                    {[0, 1, 2].map((half) => (
                        <span key={half}>
                            {decimal((frame.moneyTop * half) / 2)}
                            {half === 2 && " TL"}
                        </span>
                    ))}
                </div>
                {columns.map(({ id, label, charge }, index) => {
                    const amount = priced ? (charge?.amount ?? 0) : 0;
                    const active = id === picked;
                    return (
                        <Cell
                            key={id}
                            type={Cell === "button" ? "button" : undefined}
                            className={styles.column}
                            data-active={active}
                            aria-pressed={
                                Cell === "button" ? active : undefined
                            }
                            onClick={() => select(id)}
                        >
                            <Energy charge={charge} top={frame.energyTop} />
                            <span className={styles.hour}>
                                <span className="sr-only">
                                    {whole ? "Saat " : "Satır "}
                                </span>
                                <b data-quiet={dense && index % 3 !== 0}>
                                    {label}
                                </b>
                                {charge && priced && (
                                    <span className="sr-only">
                                        , {money(amount)}
                                    </span>
                                )}
                            </span>
                            <span
                                className={styles.money}
                                aria-hidden="true"
                                style={vars({
                                    "--paid": Number(
                                        (
                                            100 * share(amount, frame.moneyTop)
                                        ).toFixed(2),
                                    ),
                                })}
                            >
                                <span>
                                    <i className={kit.hang} />
                                </span>
                                <small
                                    className={kit.hang}
                                    data-seen={amount > 0 && (!dense || active)}
                                >
                                    {barText(amount, active)}
                                </small>
                            </span>
                        </Cell>
                    );
                })}
            </div>
        </div>
    );
}
