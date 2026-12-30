"use client";

import { useState, type CSSProperties } from "react";
import type { Language } from "@/i18n/language";
import { dayName, gapLabel, hourSpan, labels, pad2, weekday } from "./copy";
import { kurus, type DayResult, type Hour, type Result } from "./model";
import styles from "./page.module.css";

function niceScale(value: number) {
    const v = Math.max(value, 1);
    const p = 10 ** Math.floor(Math.log10(v));
    const step = [1, 1.5, 2, 3, 4, 5, 6, 8, 10].find((k) => k * p >= v) ?? 10;
    return step * p;
}

function gridSide(costs: number[], edgeCols?: number): "left" | "right" {
    const n = edgeCols ?? Math.max(1, Math.round(costs.length / 10));
    const tail = Math.max(0, ...costs.slice(-n));
    const head = Math.max(0, ...costs.slice(0, n));
    return tail > head ? "left" : "right";
}

// An hour not yet published is no gap, but it stays within reach when it has energy.
const hasFigures = (hour: Hour) =>
    (!hour.unpublished && hour.gaps.length > 0) ||
    hour.energy.some((value) => Number(value) !== 0);

export function costliestHourOf(day: DayResult) {
    let best = -1;
    let bestVal = -1;
    for (const h of day.hours) {
        const v = h.cost ? h.cost.combined.toNumber() : -1;
        if (v > bestVal) {
            bestVal = v;
            best = h.index % 24;
        }
    }
    if (best >= 0 && bestVal >= 0) return best;
    const gap = day.hours.find((h) => !h.unpublished && h.gaps.length > 0);
    return gap ? gap.index % 24 : 12;
}

export function topDayOf(result: Result) {
    let best = 0;
    let bestVal = -1;
    for (const day of result.days) {
        const v = day.summary.cost ? day.summary.cost.combined.toNumber() : -1;
        if (v > bestVal) {
            bestVal = v;
            best = day.index;
        }
    }
    return best;
}

function visibleHourBounds(day: DayResult): [number, number] {
    const busy = day.hours.filter(hasFigures);
    let a = busy.length ? busy[0]!.index % 24 : 7;
    let b = busy.length ? busy[busy.length - 1]!.index % 24 : 16;
    while (b - a < 9) {
        if (a > 0) a--;
        if (b - a < 9 && b < 23) b++;
    }
    return [a, b];
}

function MonthColumn({
    day,
    count,
    activeDayIndex,
    peekDay,
    maxCost,
    maxMade,
    tr,
    f0,
}: {
    day: DayResult;
    count: number;
    activeDayIndex: number;
    peekDay: number | null;
    maxCost: number;
    maxMade: number;
    tr: boolean;
    f0: Intl.NumberFormat;
}) {
    const sale = day.summary.cost ? day.summary.cost.loss.toNumber() : 0;
    const planCost = day.summary.cost ? day.summary.cost.kupst.toNumber() : 0;
    const all = sale + planCost;
    const isOn = day.index === activeDayIndex;
    const isPeek = day.index === peekDay;
    const near =
        Math.abs(day.index - activeDayIndex) === 1 ||
        (day.index === count - 1 && activeDayIndex === count - 3) ||
        (day.index === 0 && activeDayIndex === 2);
    const quiet = !(
        day.index === 0 ||
        (day.index === count - 1 && count % 5 === 0) ||
        (day.index + 1) % 5 === 0
    );
    const edge = day.index < 2 ? "l" : day.index > count - 3 ? "r" : undefined;

    return (
        <div
            className={`${styles.col}${isOn ? ` ${styles.on}` : ""}${isPeek ? ` ${styles.peek}` : ""}`}
        >
            <div className={styles.e}>
                {day.published > 0 && (
                    <i
                        className={styles.made}
                        style={{
                            height: `calc((var(--up) - 30px) * ${(day.made / maxMade).toFixed(4)})`,
                        }}
                    />
                )}
                {day.missing > 0 && <i className={styles.none} />}
            </div>
            <div className={styles.a}>
                <b
                    data-near={near ? "true" : "false"}
                    data-quiet={quiet ? "true" : "false"}
                >
                    {day.index + 1}
                </b>
            </div>
            <div className={styles.m}>
                {day.summary.priced > 0 && (
                    <span>
                        <i
                            className={styles.sale}
                            style={{
                                height: `calc((var(--down) - 20px) * ${(sale / maxCost).toFixed(4)})`,
                            }}
                        />
                        <i
                            className={styles.plan}
                            style={
                                planCost > 0
                                    ? {
                                          height: `max(2px, calc((var(--down) - 20px) * ${(planCost / maxCost).toFixed(4)}))`,
                                      }
                                    : { height: 0, border: 0 }
                            }
                        />
                    </span>
                )}
                {(day.summary.priced > 0 || day.missing > 0) && (
                    <small
                        data-edge={edge}
                        style={{
                            top: `calc((var(--down) - 20px) * ${(all / maxCost).toFixed(4)} + 2px)`,
                        }}
                    >
                        {day.summary.priced > 0
                            ? f0.format(Math.round(all))
                            : tr
                              ? "yok"
                              : "none"}
                    </small>
                )}
            </div>
        </div>
    );
}

function HourEnergyBars({
    hour,
    topEnergy,
}: {
    hour: Hour;
    topEnergy: number;
}) {
    const isGap = !hour.unpublished && hour.gaps.length > 0;
    const [sRaw, pRaw, oRaw] = hour.energy;
    const sNum = sRaw !== null ? Number(sRaw) : null;
    const pNum = pRaw !== null ? Number(pRaw) : null;
    const oNum = oRaw !== null ? Number(oRaw) : null;
    const ratio = (v: number) => Math.max(0, v) / topEnergy;
    const hasPair = !hour.unpublished && sNum !== null && oNum !== null;
    const lo = hasPair ? Math.min(Math.max(0, sNum), Math.max(0, oNum)) : 0;
    const hi = hasPair ? Math.max(Math.max(0, sNum), Math.max(0, oNum)) : 0;
    return (
        <div className={styles.e}>
            {isGap && <i className={styles.none} />}
            {!hour.unpublished && oNum !== null && (
                <i
                    className={styles.made}
                    style={{
                        height: `calc((var(--up) - 16px) * ${ratio(oNum).toFixed(4)})`,
                    }}
                />
            )}
            {hi > lo && (
                <i
                    className={styles.off}
                    style={{
                        bottom: `calc((var(--up) - 16px) * ${ratio(lo).toFixed(4)})`,
                        height: `calc((var(--up) - 16px) * ${(ratio(hi) - ratio(lo)).toFixed(4)})`,
                    }}
                />
            )}
            {!hour.unpublished && pNum !== null && pNum > 0 && (
                <i
                    className={styles.filed}
                    style={{
                        bottom: `calc((var(--up) - 16px) * ${ratio(pNum).toFixed(4)} - 1.5px)`,
                    }}
                />
            )}
            {!hour.unpublished && sNum !== null && sNum > 0 && (
                <i
                    className={styles.sold}
                    style={{
                        bottom: `calc((var(--up) - 16px) * ${ratio(sNum).toFixed(4)} - 1.5px)`,
                    }}
                />
            )}
        </div>
    );
}

function HourColumn({
    hour,
    position,
    visibleCount,
    activeHour,
    peekHour,
    topEnergy,
    maxCost,
    tr,
    f0,
}: {
    hour: Hour;
    position: number;
    visibleCount: number;
    activeHour: number;
    peekHour: number | null;
    topEnergy: number;
    maxCost: number;
    tr: boolean;
    f0: Intl.NumberFormat;
}) {
    const h = hour.index % 24;
    const isGap = !hour.unpublished && hour.gaps.length > 0;
    const sale = hour.cost ? hour.cost.loss.toNumber() : 0;
    const planCost = hour.cost ? hour.cost.kupst.toNumber() : 0;
    const all = sale + planCost;
    const edge =
        position < 1 ? "l" : position > visibleCount - 2 ? "r" : undefined;

    return (
        <div
            className={`${styles.col}${h === activeHour ? ` ${styles.on}` : ""}${h === peekHour ? ` ${styles.peek}` : ""}`}
        >
            <HourEnergyBars hour={hour} topEnergy={topEnergy} />
            <div className={styles.a}>
                <b
                    data-near={
                        Math.abs(h - activeHour) === 1 ? "true" : "false"
                    }
                    data-quiet={h % 4 !== 0 ? "true" : "false"}
                >
                    {pad2(h)}
                </b>
            </div>
            <div className={styles.m}>
                {hour.cost && (
                    <span>
                        <i
                            className={styles.sale}
                            style={{
                                height: `calc((var(--down) - 20px) * ${(sale / maxCost).toFixed(4)})`,
                            }}
                        />
                        <i
                            className={styles.plan}
                            style={
                                planCost > 0
                                    ? {
                                          height: `max(2px, calc((var(--down) - 20px) * ${(planCost / maxCost).toFixed(4)}))`,
                                      }
                                    : { height: 0, border: 0 }
                            }
                        />
                    </span>
                )}
                {!hour.unpublished && (
                    <small
                        data-edge={edge}
                        style={{
                            top: `calc((var(--down) - 20px) * ${(all / maxCost).toFixed(4)} + 2px)`,
                        }}
                    >
                        {isGap
                            ? tr
                                ? "yok"
                                : "none"
                            : f0.format(Math.round(all))}
                    </small>
                )}
            </div>
        </div>
    );
}

function EnergyValue({
    value,
    unpublished,
    tr,
    fMwh,
}: {
    value: string | null;
    unpublished: boolean;
    tr: boolean;
    fMwh: Intl.NumberFormat;
}) {
    if (unpublished) return <>—</>;
    if (value === null) return <>{tr ? "yok" : "none"}</>;
    return (
        <>
            {fMwh.format(Number(value)).replace("-", "−")} <small>MWh</small>
        </>
    );
}

function HourFacts({
    hour,
    activeHour,
    language,
    f0,
    f2,
    fMwh,
}: {
    hour: Hour;
    activeHour: number;
    language: Language;
    f0: Intl.NumberFormat;
    f2: Intl.NumberFormat;
    fMwh: Intl.NumberFormat;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const dirText =
        hour.direction === "deficit"
            ? tr
                ? ", sistemde açık"
                : ", system short"
            : hour.direction === "surplus"
              ? tr
                  ? ", sistemde fazla"
                  : ", system long"
              : hour.direction === "balanced"
                ? tr
                    ? ", sistem dengede"
                    : ", system balanced"
                : "";
    const priceText = (p: string | null) =>
        p === null
            ? hour.unpublished
                ? "—"
                : tr
                  ? "yok"
                  : "none"
            : f0.format(Math.round(Number(p)));

    return (
        <>
            <dl className={styles.facts}>
                <div className={styles.fHour}>
                    <dt>{t.hour}</dt>
                    <dd>{hourSpan(activeHour, activeHour + 1)}</dd>
                </div>
                <div>
                    <dt>
                        <i className={styles.kSold} aria-hidden="true" />
                        {t.sold}
                    </dt>
                    <dd>
                        <EnergyValue
                            value={hour.energy[0]}
                            unpublished={hour.unpublished}
                            tr={tr}
                            fMwh={fMwh}
                        />
                    </dd>
                </div>
                <div>
                    <dt>
                        <i className={styles.kPlan} aria-hidden="true" />
                        {t.plan}
                    </dt>
                    <dd>
                        <EnergyValue
                            value={hour.energy[1]}
                            unpublished={hour.unpublished}
                            tr={tr}
                            fMwh={fMwh}
                        />
                    </dd>
                </div>
                <div>
                    <dt>
                        <i className={styles.kOut} aria-hidden="true" />
                        {t.output}
                    </dt>
                    <dd>
                        <EnergyValue
                            value={hour.energy[2]}
                            unpublished={hour.unpublished}
                            tr={tr}
                            fMwh={fMwh}
                        />
                    </dd>
                </div>
                <div className={styles.fPrice}>
                    <dt>PTF / SMF{dirText}</dt>
                    <dd>
                        {priceText(hour.ptf)} / {priceText(hour.smf)}{" "}
                        <small>TL/MWh</small>
                    </dd>
                </div>
                {hour.cost ? (
                    <>
                        <div>
                            <dt>
                                <i className={styles.sale} aria-hidden="true" />
                                {t.loss}
                                {hour.imbalanceOpen && ` · ${t.open}`}
                            </dt>
                            <dd>
                                {f2.format(kurus(hour.cost.loss))}{" "}
                                <small>TL</small>
                            </dd>
                        </div>
                        <div>
                            <dt>
                                <i className={styles.plan} aria-hidden="true" />
                                {t.kupst}
                            </dt>
                            <dd>
                                {f2.format(kurus(hour.cost.kupst))}{" "}
                                <small>TL</small>
                            </dd>
                        </div>
                        <div className={styles.fTot}>
                            <dt>{t.combined}</dt>
                            <dd>
                                {f2.format(kurus(hour.cost.combined))}{" "}
                                <small>TL</small>
                            </dd>
                        </div>
                    </>
                ) : (
                    hour.hourlyKupst && (
                        <div>
                            <dt>
                                <i className={styles.plan} aria-hidden="true" />
                                {t.kupst}
                            </dt>
                            <dd>
                                {f2.format(kurus(hour.hourlyKupst))}{" "}
                                <small>TL</small>
                            </dd>
                        </div>
                    )
                )}
            </dl>
            {!hour.cost && (
                <p className={styles.gaprow}>
                    {hour.unpublished
                        ? `${t.unpublished}.`
                        : tr
                          ? `${hour.gaps.map((g) => gapLabel(g, language)).join(", ")}. Bu saat hesaba katılmadı.`
                          : `${hour.gaps.map((g) => gapLabel(g, language)).join(", ")}. This hour is left out.`}
                </p>
            )}
        </>
    );
}

export function PicturePanel({
    result,
    month,
    language,
    activeDayIndex,
    requestedHour,
    onSelect,
    f0,
    f1,
    f2,
    fMwh,
}: {
    result: Result;
    month: string;
    language: Language;
    activeDayIndex: number;
    requestedHour: number;
    onSelect: (day: number, hour: number) => void;
    f0: Intl.NumberFormat;
    f1: Intl.NumberFormat;
    f2: Intl.NumberFormat;
    fMwh: Intl.NumberFormat;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const [peekDay, setPeekDay] = useState<number | null>(null);
    const [peekHour, setPeekHour] = useState<number | null>(null);

    const activeDay = result.days[activeDayIndex]!;
    const [hourStart, hourEnd] = visibleHourBounds(activeDay);
    const activeHour =
        requestedHour < hourStart || requestedHour > hourEnd
            ? Math.min(hourEnd, Math.max(hourStart, costliestHourOf(activeDay)))
            : requestedHour;
    const selectedHour = activeDay.hours[activeHour]!;

    const dayCosts = result.days.map((d) =>
        d.summary.cost ? d.summary.cost.combined.toNumber() : 0,
    );
    const monthMaxCost = niceScale(Math.max(0, ...dayCosts));
    const monthMaxMade = Math.max(1, ...result.days.map((d) => d.made));
    const visibleHours = activeDay.hours.slice(hourStart, hourEnd + 1);
    const hourCosts = visibleHours.map((h) =>
        h.cost ? h.cost.combined.toNumber() : 0,
    );
    const allMonthHourMax = Math.max(
        0,
        ...result.hours.map((h) => (h.cost ? h.cost.combined.toNumber() : 0)),
    );
    const dayMaxCost = niceScale(
        Math.max(
            0,
            ...activeDay.hours.map((h) =>
                h.cost ? h.cost.combined.toNumber() : 0,
            ),
            allMonthHourMax / 4,
        ),
    );
    const monthTopEnergy = Math.max(
        0.1,
        ...result.hours.flatMap((h) =>
            h.unpublished ? [0] : h.energy.map((v) => Number(v ?? 0)),
        ),
    );

    const daySumSale = activeDay.hours.reduce(
        (acc, h) => acc + (h.cost ? Number(h.energy[0] ?? 0) : 0),
        0,
    );
    const daySumOut = activeDay.hours.reduce(
        (acc, h) => acc + (h.cost ? Number(h.energy[2] ?? 0) : 0),
        0,
    );
    const dayOpen = activeDay.summary.open ? `, ${t.open}` : "";
    const dayAmountText = activeDay.summary.cost
        ? `${f0.format(activeDay.summary.cost.combined.round(0, 1).toNumber())} TL${dayOpen}`
        : "";
    const dayFactsText =
        activeDay.summary.priced > 0
            ? activeDay.summary.priced < 24
                ? tr
                    ? `${activeDay.summary.priced} saat: satış ${f1.format(daySumSale)}, üretim ${f1.format(daySumOut)} MWh`
                    : `${activeDay.summary.priced} ${activeDay.summary.priced === 1 ? "hour" : "hours"}: sale ${f1.format(daySumSale)}, output ${f1.format(daySumOut)} MWh`
                : tr
                  ? `Satış ${f1.format(daySumSale)}, üretim ${f1.format(daySumOut)} MWh`
                  : `Sale ${f1.format(daySumSale)}, output ${f1.format(daySumOut)} MWh`
            : "";

    const monthValueText = `${dayName(month, activeDayIndex, language)}, ${dayAmountText || (activeDay.published === 0 ? t.unpublished : tr ? "yok" : "none")}`;
    const hourValueText = `${hourSpan(activeHour, activeHour + 1)}, ${selectedHour.cost ? `${f2.format(kurus(selectedHour.cost.combined))} TL${selectedHour.imbalanceOpen ? `, ${t.open}` : ""}` : selectedHour.unpublished ? t.unpublished : selectedHour.gaps.map((g) => gapLabel(g, language)).join(", ")}`;

    return (
        <>
            <div
                className={`${styles.scene} ${styles.month}`}
                style={
                    {
                        "--n": result.days.length,
                        "--at": activeDayIndex,
                    } as CSSProperties
                }
            >
                <div className={styles.sky}>
                    <svg
                        viewBox="0 0 800 210"
                        preserveAspectRatio="none"
                        aria-hidden="true"
                    >
                        <path d="M0 122l64 -24 37 27 79 -43 70 42 104 -74 29 19 68 -24 27 8 35 -17 52 31 32 12 34 5 87 -38 62 30 20 -4v138H0Z" />
                    </svg>
                </div>
                <span className={styles.tag}>{t.output}</span>
                <div className={styles.beam} />
                <div
                    className={styles.grid}
                    data-side={gridSide(dayCosts, 3)}
                    data-side-mobile={gridSide(dayCosts, 5)}
                >
                    <span style={{ top: "calc(50% - 1px)" }}>
                        {f0.format(monthMaxCost * 0.5)}
                    </span>
                    <span style={{ top: "calc(100% - 1px)" }}>
                        {f0.format(monthMaxCost)} TL
                    </span>
                </div>
                <input
                    className={styles.pick}
                    type="range"
                    min={0}
                    max={result.days.length - 1}
                    step={1}
                    value={activeDayIndex}
                    aria-label={tr ? "Gün" : "Day"}
                    aria-valuetext={monthValueText}
                    onChange={(e) => {
                        const d = Number(e.target.value);
                        onSelect(d, costliestHourOf(result.days[d]!));
                    }}
                    onPointerMove={(e) => {
                        if (e.pointerType !== "mouse") return;
                        const r = e.currentTarget.getBoundingClientRect();
                        setPeekDay(
                            Math.min(
                                result.days.length - 1,
                                Math.max(
                                    0,
                                    Math.floor(
                                        ((e.clientX - r.left) / r.width) *
                                            result.days.length,
                                    ),
                                ),
                            ),
                        );
                    }}
                    onPointerLeave={() => setPeekDay(null)}
                />
                <div className={styles.cols} aria-hidden="true">
                    {result.days.map((d) => (
                        <MonthColumn
                            key={d.day}
                            day={d}
                            count={result.days.length}
                            activeDayIndex={activeDayIndex}
                            peekDay={peekDay}
                            maxCost={monthMaxCost}
                            maxMade={monthMaxMade}
                            tr={tr}
                            f0={f0}
                        />
                    ))}
                </div>
            </div>

            <i
                className={styles.wedge}
                aria-hidden="true"
                style={{
                    clipPath: `polygon(${(100 * activeDayIndex) / result.days.length}% 0,${(100 * (activeDayIndex + 1)) / result.days.length}% 0,100% 100%,0 100%)`,
                }}
            />

            <div
                className={styles.day}
                data-wide={visibleHours.length > 14 ? "true" : "false"}
            >
                <div className={styles.dayhead}>
                    <button
                        type="button"
                        aria-label={tr ? "Önceki gün" : "Previous day"}
                        disabled={activeDayIndex === 0}
                        onClick={() => {
                            const d = activeDayIndex - 1;
                            onSelect(d, costliestHourOf(result.days[d]!));
                        }}
                    >
                        <svg
                            width="20"
                            height="20"
                            viewBox="0 0 20 20"
                            aria-hidden="true"
                        >
                            <path
                                d="M12 4l-6 6 6 6"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2"
                                strokeLinecap="round"
                                strokeLinejoin="round"
                            />
                        </svg>
                    </button>
                    <h2>
                        {dayName(month, activeDayIndex, language)}{" "}
                        <span className={styles.fullDay}>
                            {weekday(month, activeDayIndex, language, false)}
                        </span>
                        <span className={styles.shortDay} aria-hidden="true">
                            {weekday(month, activeDayIndex, language, true)}
                        </span>
                    </h2>
                    <button
                        type="button"
                        aria-label={tr ? "Sonraki gün" : "Next day"}
                        disabled={activeDayIndex === result.days.length - 1}
                        onClick={() => {
                            const d = activeDayIndex + 1;
                            onSelect(d, costliestHourOf(result.days[d]!));
                        }}
                    >
                        <svg
                            width="20"
                            height="20"
                            viewBox="0 0 20 20"
                            aria-hidden="true"
                        >
                            <path
                                d="M8 4l6 6-6 6"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2"
                                strokeLinecap="round"
                                strokeLinejoin="round"
                            />
                        </svg>
                    </button>
                    <small>{dayFactsText}</small>
                    <strong>{dayAmountText}</strong>
                </div>

                <div
                    className={styles.scene}
                    style={
                        {
                            "--n": visibleHours.length,
                            "--at": activeHour - hourStart,
                        } as CSSProperties
                    }
                >
                    <div className={styles.beam} />
                    <div
                        className={styles.grid}
                        data-side={gridSide(hourCosts)}
                    >
                        <span style={{ top: "calc(50% - 1px)" }}>
                            {f0.format(dayMaxCost * 0.5)}
                        </span>
                        <span style={{ top: "calc(100% - 1px)" }}>
                            {f0.format(dayMaxCost)} TL
                        </span>
                    </div>
                    <input
                        className={styles.pick}
                        type="range"
                        min={hourStart}
                        max={hourEnd}
                        step={1}
                        value={activeHour}
                        aria-label={tr ? "Saat" : "Hour"}
                        aria-valuetext={hourValueText}
                        onChange={(e) =>
                            onSelect(activeDayIndex, Number(e.target.value))
                        }
                        onPointerMove={(e) => {
                            if (e.pointerType !== "mouse") return;
                            const r = e.currentTarget.getBoundingClientRect();
                            const k = Math.min(
                                visibleHours.length - 1,
                                Math.max(
                                    0,
                                    Math.floor(
                                        ((e.clientX - r.left) / r.width) *
                                            visibleHours.length,
                                    ),
                                ),
                            );
                            setPeekHour(hourStart + k);
                        }}
                        onPointerLeave={() => setPeekHour(null)}
                    />
                    <div className={styles.cols} aria-hidden="true">
                        {visibleHours.map((q, k) => (
                            <HourColumn
                                key={q.index}
                                hour={q}
                                position={k}
                                visibleCount={visibleHours.length}
                                activeHour={activeHour}
                                peekHour={peekHour}
                                topEnergy={monthTopEnergy}
                                maxCost={dayMaxCost}
                                tr={tr}
                                f0={f0}
                            />
                        ))}
                    </div>
                </div>

                <HourFacts
                    hour={selectedHour}
                    activeHour={activeHour}
                    language={language}
                    f0={f0}
                    f2={f2}
                    fMwh={fMwh}
                />
            </div>
        </>
    );
}
