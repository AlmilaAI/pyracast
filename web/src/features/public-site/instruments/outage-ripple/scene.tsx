"use client";

import type { CSSProperties } from "react";
import { formatDay } from "@/lib/format/time";
import { DragRange } from "../drag-range";
import { linearScale } from "../drawing";
import { clock } from "../gates";
import kit from "../instrument.module.css";
import { Ridge } from "../ridge";
import { DRAG_STEP_MIN, type OutageEvaluation, type SunnyHour } from "./model";
import styles from "./page.module.css";

const vars = (values: Record<string, number>) => values as CSSProperties;

function clamp(value: number, min: number, max: number): number {
    return Math.min(max, Math.max(min, value));
}

function snapToStep(value: number, min: number, max: number): number {
    const snapped = Math.round(value / DRAG_STEP_MIN) * DRAG_STEP_MIN;
    return clamp(snapped, min, max);
}

function compactRowText(hour: SunnyHour): string {
    const sale = clock(hour.saleLimitMin);
    const plan = clock(hour.planLimitMin);
    if (hour.state === "sale_and_plan") {
        return `satış son ${sale} · plan son ${plan}`;
    }
    if (hour.state === "plan_only") {
        return `satış kapandı · plan son ${plan}`;
    }
    return `kapandı (son ${plan})`;
}

export function OutageScene({
    evaluation,
    enabled,
    onDragStart,
    onDragReturn,
}: {
    evaluation: OutageEvaluation;
    enabled: boolean;
    onDragStart: (minute: number) => void;
    onDragReturn: (minute: number) => void;
}) {
    const {
        day,
        seller,
        hours,
        affectedHours,
        startMin,
        startDay,
        returnClockMin,
        returnNextDay,
        endMin,
        hasTomorrowSun,
    } = evaluation;
    const supplierMode = seller === "supplier";
    const firstHour = hours[0]!.hour;
    const lastHour = hours.at(-1)!.hour;
    const axisStartMin = firstHour * 60;
    const axisEndMin = (lastHour + 1) * 60;
    const count = hours.length;
    const crowded = count > 13;

    const place = linearScale([axisStartMin, axisEndMin], [0, 100]);
    const sunShape = (x: number) => Math.sin((Math.PI * x) / 100);

    const startPct = Number(clamp(place(startMin), 0, 100).toFixed(2));
    const endPct = Number(clamp(place(endMin), 0, 100).toFixed(2));
    const bandWidth = Number(Math.max(0, endPct - startPct).toFixed(2));
    const hasVisibleBand = bandWidth > 0;

    const startTag =
        startMin < axisStartMin
            ? `‹ ${clock(startMin)}`
            : startMin > axisEndMin
              ? `${clock(startMin)} ›`
              : clock(startMin);
    const returnTag = returnNextDay
        ? `${clock(returnClockMin)} yarın ›`
        : endMin < axisStartMin
          ? `‹ ${clock(returnClockMin)}`
          : endMin > axisEndMin
            ? `${clock(returnClockMin)} ›`
            : clock(returnClockMin);

    const startDragMax = axisEndMin - DRAG_STEP_MIN;
    const returnDragMin = axisStartMin + DRAG_STEP_MIN;
    const startDragValue = snapToStep(startMin, axisStartMin, startDragMax);
    const returnDragValue = snapToStep(endMin, returnDragMin, axisEndMin);

    const handleStartDrag = (next: number) => {
        if (!returnNextDay && next >= returnClockMin) {
            onDragStart(Math.max(axisStartMin, returnClockMin - DRAG_STEP_MIN));
            return;
        }
        onDragStart(next);
    };

    const handleReturnDrag = (next: number) => {
        if (
            !returnNextDay &&
            startMin < axisEndMin - DRAG_STEP_MIN &&
            next <= startMin
        ) {
            onDragReturn(Math.min(axisEndMin, startMin + DRAG_STEP_MIN));
            return;
        }
        onDragReturn(next);
    };

    return (
        <div className={styles.sceneWrap}>
            <div className={styles.scene}>
                <div
                    className={styles.plot}
                    style={vars({
                        "--count": count,
                        "--start": startPct,
                        "--end": endPct,
                        "--band-start": startPct,
                        "--band-width": bandWidth,
                    })}
                >
                    <div className={styles.sky} aria-hidden="true">
                        <Ridge className={styles.ridge} />
                    </div>
                    <b className={styles.date} aria-hidden="true">
                        Bugün, {formatDay("tr", day)}
                    </b>

                    {hasVisibleBand && (
                        <div
                            className={styles.faultBand}
                            data-next-day={returnNextDay}
                            aria-hidden="true"
                        />
                    )}

                    {/* Start handle rail (upper sky) */}
                    <div className={`${styles.rail} ${styles.startRail}`}>
                        <span className={styles.markLine} aria-hidden="true" />
                        <span className={styles.markTag} aria-hidden="true">
                            {startTag}
                        </span>
                        <DragRange
                            id="outage-start-drag"
                            label="Arıza başlangıcı"
                            min={axisStartMin}
                            max={startDragMax}
                            step={DRAG_STEP_MIN}
                            value={startDragValue}
                            valueText={
                                startDay !== day
                                    ? `Arıza başlangıcı ${formatDay("tr", startDay)} ${clock(startMin)}`
                                    : `Arıza başlangıcı ${clock(startMin)}`
                            }
                            disabled={!enabled}
                            onChange={handleStartDrag}
                            className={styles.bandRange}
                        />
                        <i
                            className={`${kit.handle} ${styles.bandHandle}`}
                            aria-hidden="true"
                        />
                    </div>

                    {/* Return handle rail (lower sky, no overlap with start rail) */}
                    <div className={`${styles.rail} ${styles.endRail}`}>
                        <span className={styles.markLine} aria-hidden="true" />
                        <span className={styles.markTag} aria-hidden="true">
                            {returnTag}
                        </span>
                        <DragRange
                            id="outage-return-drag"
                            label="Beklenen dönüş"
                            min={returnDragMin}
                            max={axisEndMin}
                            step={DRAG_STEP_MIN}
                            value={returnDragValue}
                            valueText={
                                returnNextDay
                                    ? `Beklenen dönüş ${clock(returnClockMin)} yarın`
                                    : `Beklenen dönüş ${clock(returnClockMin)}`
                            }
                            disabled={!enabled}
                            onChange={handleReturnDrag}
                            className={styles.bandRange}
                        />
                        <i
                            className={`${kit.handle} ${styles.bandHandle}`}
                            aria-hidden="true"
                        />
                    </div>

                    {/* Sun-shaped columns above the horizon line */}
                    <ol className={styles.columns} aria-hidden="true">
                        {hours.map((item) => (
                            <li
                                key={item.hour}
                                data-affected={item.affected}
                                data-state={
                                    supplierMode ? "affected" : item.state
                                }
                                style={vars({
                                    "--tall": Math.round(
                                        100 *
                                            (0.16 +
                                                0.84 *
                                                    sunShape(
                                                        place(
                                                            item.hour * 60 + 30,
                                                        ),
                                                    )),
                                    ),
                                    "--shut": supplierMode
                                        ? 0
                                        : item.state === "sale_and_plan"
                                          ? 0
                                          : item.state === "plan_only"
                                            ? 50
                                            : 100,
                                })}
                            >
                                <span className={styles.bar}>
                                    <i />
                                </span>
                                <b
                                    className={styles.hourLabel}
                                    data-quiet={
                                        crowded &&
                                        item.hour % 2 > 0 &&
                                        !item.affected
                                    }
                                >
                                    {clock(item.hour * 60).slice(0, 2)}
                                </b>
                            </li>
                        ))}
                    </ol>
                </div>

                {!supplierMode && affectedHours.length > 0 && (
                    <div className={styles.deadlineRows} aria-hidden="true">
                        <div className={styles.deadlineGroup}>
                            <span className={styles.deadlineLabel}>
                                Satış için son saat
                            </span>
                            <ol className={styles.deadlineRow}>
                                {hours.map((item) => (
                                    <li key={item.hour}>
                                        {item.affected ? (
                                            <span data-closed={item.saleClosed}>
                                                {clock(item.saleLimitMin)}
                                            </span>
                                        ) : null}
                                    </li>
                                ))}
                            </ol>
                        </div>
                        <div className={styles.deadlineGroup}>
                            <span className={styles.deadlineLabel}>
                                Plan için son saat
                            </span>
                            <ol className={styles.deadlineRow}>
                                {hours.map((item) => (
                                    <li key={item.hour}>
                                        {item.affected ? (
                                            <span data-closed={item.planClosed}>
                                                {clock(item.planLimitMin)}
                                            </span>
                                        ) : null}
                                    </li>
                                ))}
                            </ol>
                        </div>
                    </div>
                )}
            </div>

            <p className={styles.key} aria-hidden="true">
                {supplierMode ? (
                    <>
                        <span>Etkilenen saat</span>
                        <span data-look="band">Arıza aralığı</span>
                    </>
                ) : (
                    <>
                        <span>Satış ve plan açık</span>
                        <span data-look="plan">Yalnız plan</span>
                        <span data-look="shut">Kapandı</span>
                        <span data-look="band">Arıza aralığı</span>
                    </>
                )}
            </p>

            {!supplierMode && affectedHours.length > 0 && (
                <ul className={styles.compactList} aria-hidden="true">
                    {affectedHours.map((item) => (
                        <li key={item.hour} data-state={item.state}>
                            <strong>{item.span}</strong>
                            <span>{compactRowText(item)}</span>
                        </li>
                    ))}
                </ul>
            )}

            <div className={styles.srOnly}>
                {supplierMode ? (
                    <table>
                        <caption>Arıza aralığındaki gündüz saatleri</caption>
                        <thead>
                            <tr>
                                <th scope="col">Saat</th>
                                <th scope="col">Durum</th>
                            </tr>
                        </thead>
                        <tbody>
                            {affectedHours.length === 0 ? (
                                <tr>
                                    <th scope="row">—</th>
                                    <td>
                                        {hasTomorrowSun
                                            ? "Bugün gündüz saati kalmadı; arıza yarına sarkıyor."
                                            : "Bu saatlerde güneş yok."}
                                    </td>
                                </tr>
                            ) : (
                                affectedHours.map((item) => (
                                    <tr key={item.hour}>
                                        <th scope="row">{item.span}</th>
                                        <td>Arıza aralığında</td>
                                    </tr>
                                ))
                            )}
                        </tbody>
                    </table>
                ) : (
                    <table>
                        <caption>
                            Etkilenen güneşli saatler ve son düzeltme zamanları
                        </caption>
                        <thead>
                            <tr>
                                <th scope="col">Saat</th>
                                <th scope="col">Satış (GİP) son</th>
                                <th scope="col">Plan (KGÜP) son</th>
                                <th scope="col">Durum</th>
                            </tr>
                        </thead>
                        <tbody>
                            {affectedHours.length === 0 ? (
                                <tr>
                                    <th scope="row">—</th>
                                    <td>—</td>
                                    <td>—</td>
                                    <td>
                                        {hasTomorrowSun
                                            ? "Bugün güneşli saat kalmadı; yarın için yukarıdaki satıra bakın."
                                            : "Bu saatlerde güneş yok; satış ve plan değişmez."}
                                    </td>
                                </tr>
                            ) : (
                                affectedHours.map((item) => (
                                    <tr key={item.hour}>
                                        <th scope="row">{item.span}</th>
                                        <td>{clock(item.saleLimitMin)}</td>
                                        <td>{clock(item.planLimitMin)}</td>
                                        <td>
                                            {item.state === "sale_and_plan"
                                                ? "Satış ve plan açık"
                                                : item.state === "plan_only"
                                                  ? "Yalnız plan açık"
                                                  : "Kapandı"}
                                        </td>
                                    </tr>
                                ))
                            )}
                        </tbody>
                    </table>
                )}
            </div>
        </div>
    );
}
