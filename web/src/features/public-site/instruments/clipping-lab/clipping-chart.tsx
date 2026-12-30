"use client";

import { useId, useRef, type CSSProperties, type PointerEvent } from "react";
import { DragRange } from "../drag-range";
import kit from "../instrument.module.css";
import { Ridge } from "../ridge";
import {
    AC_CAP_MW,
    CLIP_BOTTOM,
    CLIP_LEFT,
    CLIP_RIGHT,
    CLIP_SVG_H,
    CLIP_SVG_W,
    CLOUD_DEPTH_MAX,
    CLOUD_DEPTH_MIN,
    CLOUD_HOUR_MAX,
    CLOUD_HOUR_MIN,
    CLOUD_HOUR_STEP,
    formatHalfHour,
    formatLostEnergy,
    formatRatio,
    hourToPct,
    hourToX,
    mwToY,
    type ClippingEvaluation,
} from "./model";
import styles from "./page.module.css";

const X_TICKS = [6, 9, 12, 15, 18] as const;

const CLOUD_OUTLINE =
    "M-43 51a14 14 0 0 1-1-28 19 19 0 0 1 19-14 24 24 0 0 1 39 0 18 18 0 0 1 26 13 15 15 0 1 1 2 29Z";

function yTicksFor(yMaxMw: number): readonly number[] {
    if (yMaxMw <= 15) return [0, 5, 10, 15];
    return [0, 5, 10, 15, 20];
}

export function ClippingChart({
    evalState,
    enabled,
    onHourChange,
    onDepthChange,
}: {
    evalState: ClippingEvaluation;
    enabled: boolean;
    onHourChange: (hour: number) => void;
    onDepthChange: (depth: number) => void;
}) {
    const hatchId = useId();
    const vapourId = useId();
    const mouseDragRef = useRef<{
        startY: number;
        startDepth: number;
        engaged: boolean;
    } | null>(null);

    const { yMaxMw, cloudHour, cloudDepthPct } = evalState;
    const yTicks = yTicksFor(yMaxMw);
    const capY = mwToY(AC_CAP_MW, yMaxMw);

    const rangeLeftPct = hourToPct(CLOUD_HOUR_MIN);
    const rangeRightPct = hourToPct(CLOUD_HOUR_MAX);
    const rangeWidthPct = Number((rangeRightPct - rangeLeftPct).toFixed(2));
    const shadeOpacity =
        cloudDepthPct === 0
            ? 0
            : Number((0.06 + (cloudDepthPct / 100) * 0.28).toFixed(3));
    const depthAtPct = Number(
        (
            ((cloudDepthPct - CLOUD_DEPTH_MIN) /
                (CLOUD_DEPTH_MAX - CLOUD_DEPTH_MIN)) *
            100
        ).toFixed(2),
    );

    const handleSkyPointerDown = (event: PointerEvent<HTMLInputElement>) => {
        if (event.pointerType !== "mouse") {
            mouseDragRef.current = null;
            return;
        }
        mouseDragRef.current = {
            startY: event.clientY,
            startDepth: cloudDepthPct,
            engaged: false,
        };
    };

    const handleSkyPointerMove = (event: PointerEvent<HTMLInputElement>) => {
        const drag = mouseDragRef.current;
        if (!drag || event.pointerType !== "mouse" || !(event.buttons & 1)) {
            return;
        }
        const dy = event.clientY - drag.startY;
        if (!drag.engaged && Math.abs(dy) < 12) return;
        drag.engaged = true;
        const nextDepth = Math.min(
            CLOUD_DEPTH_MAX,
            Math.max(CLOUD_DEPTH_MIN, Math.round(drag.startDepth + dy * 0.7)),
        );
        if (nextDepth !== cloudDepthPct) {
            onDepthChange(nextDepth);
        }
    };

    const clearMouseDrag = () => {
        mouseDragRef.current = null;
    };

    return (
        <div className={styles.scene}>
            <div className={styles.canvas}>
                <Ridge className={styles.ridge} />
                <div className={styles.sky}>
                    <span className={styles.sun} aria-hidden="true" />
                    <div
                        className={styles.cloudRangeWrap}
                        style={
                            {
                                "--left": `${rangeLeftPct}%`,
                                "--width": `${rangeWidthPct}%`,
                            } as CSSProperties
                        }
                        onPointerDown={handleSkyPointerDown}
                        onPointerUp={clearMouseDrag}
                        onPointerCancel={clearMouseDrag}
                    >
                        <DragRange
                            id="clip-cloud-hour"
                            name="cloudHour"
                            label="Bulut saatini sürükleyin"
                            min={CLOUD_HOUR_MIN}
                            max={CLOUD_HOUR_MAX}
                            step={CLOUD_HOUR_STEP}
                            value={cloudHour}
                            valueText={`Saat ${formatHalfHour(cloudHour)}, %${cloudDepthPct} bulut`}
                            disabled={!enabled}
                            onChange={onHourChange}
                            onPointerMove={handleSkyPointerMove}
                            onCommit={clearMouseDrag}
                            onCancel={clearMouseDrag}
                            className={styles.cloudRange}
                        />
                        <div aria-hidden="true" className={styles.clouds}>
                            <div
                                data-testid="cloud-indicator"
                                className={`${styles.cloud} ${kit.walk}`}
                                style={
                                    {
                                        "--at": evalState.cloudCenterPct,
                                        "--shade": shadeOpacity,
                                    } as CSSProperties
                                }
                                data-absent={cloudDepthPct === 0 || undefined}
                            >
                                <i className={styles.shade} />
                                <svg viewBox="-62 -6 124 60">
                                    <defs>
                                        <linearGradient
                                            id={vapourId}
                                            x2="0"
                                            y2="1"
                                        >
                                            <stop stopColor="var(--white)" />
                                            <stop
                                                offset=".5"
                                                stopColor="var(--neutral-33)"
                                            />
                                            <stop
                                                offset="1"
                                                stopColor="var(--green-247)"
                                            />
                                        </linearGradient>
                                    </defs>
                                    <path
                                        d={CLOUD_OUTLINE}
                                        fill={`url(#${vapourId})`}
                                    />
                                    <text
                                        y="32"
                                        textAnchor="middle"
                                        className={styles.cloudText}
                                    >
                                        {`%${cloudDepthPct} · ${formatHalfHour(cloudHour)}`}
                                    </text>
                                </svg>
                                <i className={kit.handle} />
                            </div>
                        </div>
                    </div>
                </div>

                <svg
                    className={styles.chartSvg}
                    viewBox={`0 0 ${CLIP_SVG_W} ${CLIP_SVG_H}`}
                    role="img"
                    aria-label={`DC/AC ${formatRatio(evalState.dcAcRatio)} santral eğrisi: saat ${formatHalfHour(cloudHour)}, %${cloudDepthPct} bulut, sayaçta kayıp ${formatLostEnergy(evalState)}`}
                    data-testid="clipping-svg"
                >
                    <defs>
                        <pattern
                            id={hatchId}
                            width="8"
                            height="8"
                            patternUnits="userSpaceOnUse"
                            patternTransform="rotate(-45)"
                        >
                            <rect
                                width="8"
                                height="8"
                                className={styles.lossHatchBg}
                            />
                            <line
                                x1="0"
                                y1="0"
                                x2="0"
                                y2="8"
                                className={styles.lossHatchStroke}
                            />
                        </pattern>
                    </defs>

                    <g aria-hidden="true">
                        {yTicks.map((tick) => {
                            const y = mwToY(tick, yMaxMw);
                            return (
                                <g key={tick}>
                                    <line
                                        x1={CLIP_LEFT}
                                        y1={y}
                                        x2={CLIP_RIGHT}
                                        y2={y}
                                        className={
                                            tick === 0
                                                ? styles.axisLine
                                                : styles.gridLine
                                        }
                                    />
                                    <text
                                        x={CLIP_LEFT - 8}
                                        y={y + 4}
                                        textAnchor="end"
                                        className={styles.axisText}
                                    >
                                        {tick}
                                    </text>
                                </g>
                            );
                        })}
                        <text
                            x={CLIP_LEFT - 8}
                            y={mwToY(yMaxMw, yMaxMw) - 14}
                            textAnchor="end"
                            className={styles.axisUnit}
                        >
                            MW
                        </text>

                        {X_TICKS.map((hour) => (
                            <text
                                key={hour}
                                x={hourToX(hour)}
                                y={CLIP_BOTTOM + 22}
                                textAnchor={hour === 6 ? "start" : "middle"}
                                className={styles.axisText}
                            >
                                {`${String(hour).padStart(2, "0")}:00`}
                            </text>
                        ))}
                    </g>

                    {/* Clipped reserve dome: tolerance look */}
                    {evalState.clearClipReservePath && (
                        <path
                            data-testid="clip-reserve-band"
                            d={evalState.clearClipReservePath}
                            className={styles.clipReserve}
                        />
                    )}

                    {/* Delivered AC area */}
                    <path
                        d={evalState.deliveredAcAreaPath}
                        className={styles.deliveredAcArea}
                    />

                    {/* Part of clipped reserve consumed by the cloud */}
                    {evalState.absorbedBandPath && (
                        <path
                            data-testid="absorbed-band"
                            d={evalState.absorbedBandPath}
                            className={styles.absorbedFill}
                        />
                    )}

                    {/* Post-cloud DC potential dip inside reserve */}
                    {cloudDepthPct > 0 && (
                        <path
                            d={evalState.cloudDcPath}
                            className={styles.cloudDcPath}
                        />
                    )}

                    {/* Lost AC energy below inverter cap: KÜPST hatch */}
                    {evalState.acLossBandPath && (
                        <path
                            data-testid="ac-loss-band"
                            d={evalState.acLossBandPath}
                            fill={`url(#${hatchId})`}
                            className={styles.acLossStroke}
                        />
                    )}

                    {/* DC potential dashed curve */}
                    <path
                        data-testid="clear-dc-path"
                        d={evalState.clearDcPath}
                        className={styles.clearDcPath}
                    />

                    {/* Inverter AC cap line */}
                    <line
                        data-testid="ac-cap-line"
                        x1={CLIP_LEFT}
                        y1={capY}
                        x2={CLIP_RIGHT}
                        y2={capY}
                        className={styles.acCapLine}
                    />
                    <text
                        x={CLIP_RIGHT - 4}
                        y={capY - 6}
                        textAnchor="end"
                        className={styles.acCapLabel}
                    >
                        10 MW AC sınır
                    </text>

                    {/* Delivered AC curve */}
                    <path
                        data-testid="delivered-ac-path"
                        d={evalState.deliveredAcPath}
                        className={styles.deliveredAcPath}
                    />
                </svg>
            </div>

            <div className={`${styles.depthControl} ${kit.controls}`}>
                <div className={styles.depthHead}>
                    <label htmlFor="clip-cloud-depth">Bulut karartması</label>
                    <strong>%{cloudDepthPct}</strong>
                </div>
                <div
                    className={`${kit.ruler} ${styles.depthRuler}`}
                    style={{ "--at": depthAtPct } as CSSProperties}
                >
                    <div className={kit.rail}>
                        <div className={styles.depthFill} aria-hidden="true" />
                        <DragRange
                            id="clip-cloud-depth"
                            name="cloudDepthRange"
                            label="Bulut karartması yüzde"
                            min={CLOUD_DEPTH_MIN}
                            max={CLOUD_DEPTH_MAX}
                            step={1}
                            value={cloudDepthPct}
                            valueText={`Yüzde ${cloudDepthPct} bulut`}
                            disabled={!enabled}
                            onChange={onDepthChange}
                            className={kit.railRange}
                        />
                        <i
                            className={`${kit.handle} ${kit.walk}`}
                            aria-hidden="true"
                        />
                    </div>
                </div>
            </div>
        </div>
    );
}
