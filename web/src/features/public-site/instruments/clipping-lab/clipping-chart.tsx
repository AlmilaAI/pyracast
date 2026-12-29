"use client";

import { memo, useId, type CSSProperties } from "react";
import {
    AC_CAP_MW,
    CLIP_BOTTOM,
    CLIP_LEFT,
    CLIP_RIGHT,
    CLIP_SVG_H,
    CLIP_SVG_W,
    CLIP_TOP,
    STATIC_CLEAR_SKY,
    formatHalfHour,
    formatMwh,
    formatRatio,
    hourToX,
    mwToY,
    type ClippingEvaluation,
    type DcAcRatio,
} from "./model";
import styles from "./page.module.css";

const Y_TICKS = [0, 5, 10, 14] as const;
const X_TICKS = [6, 9, 12, 15, 18, 20] as const;

const StaticClearSkyLayer = memo(function StaticClearSkyLayer({
    dcAcRatio,
}: {
    dcAcRatio: DcAcRatio;
}) {
    const base = STATIC_CLEAR_SKY[dcAcRatio];
    const capY = mwToY(AC_CAP_MW);

    return (
        <g data-testid="static-clear-sky-layer">
            {Y_TICKS.map((tick) => {
                const y = mwToY(tick);
                return (
                    <g key={tick}>
                        <line
                            x1={CLIP_LEFT}
                            y1={y}
                            x2={CLIP_RIGHT}
                            y2={y}
                            className={styles.gridLine}
                        />
                        <text
                            x={CLIP_LEFT - 10}
                            y={y + 4}
                            textAnchor="end"
                            className={styles.axisText}
                        >
                            {`${tick} MW`}
                        </text>
                    </g>
                );
            })}

            {base.clearClipReservePath && (
                <path
                    d={base.clearClipReservePath}
                    className={styles.clipReserveIdle}
                />
            )}

            <path
                data-testid="clear-dc-path"
                d={base.clearDcPath}
                className={styles.clearDcPath}
            />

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
                y={capY - 7}
                textAnchor="end"
                className={styles.acCapLabel}
            >
                10 MW AC sınır
            </text>

            {X_TICKS.map((hour) => (
                <text
                    key={hour}
                    x={hourToX(hour)}
                    y={CLIP_BOTTOM + 24}
                    textAnchor={
                        hour === 6 ? "start" : hour === 20 ? "end" : "middle"
                    }
                    className={styles.axisText}
                >
                    {`${String(hour).padStart(2, "0")}:00`}
                </text>
            ))}
        </g>
    );
});

export function ClippingChart({
    evalState,
}: {
    evalState: ClippingEvaluation;
}) {
    const hatchId = useId();
    const cloudOffsetX = evalState.cloudCenterX - CLIP_LEFT;

    return (
        <div className={styles.chartBox}>
            <div className={styles.legend}>
                <span className={styles.legendItem}>
                    <span className={styles.swatchClearDc} aria-hidden="true" />
                    Açık gökyüzü DC (santral düzeyi)
                </span>
                <span className={styles.legendItem}>
                    <span
                        className={styles.swatchDeliveredAc}
                        aria-hidden="true"
                    />
                    Teslim edilen AC çıkış (MW)
                </span>
                <span className={styles.legendItem}>
                    <span
                        className={styles.swatchAbsorbed}
                        aria-hidden="true"
                    />
                    Kırpma rezervi emdi
                </span>
                <span className={styles.legendItem}>
                    <span className={styles.swatchAcLoss} aria-hidden="true" />
                    AC kayıp enerji (MWh)
                </span>
            </div>

            <svg
                className={styles.chartSvg}
                viewBox={`0 0 ${CLIP_SVG_W} ${CLIP_SVG_H}`}
                role="img"
                aria-label={`DC/AC ${formatRatio(evalState.dcAcRatio)} santral eğrisi: saat ${formatHalfHour(evalState.cloudHour)} bulutu (%${evalState.cloudDepthPct}), kayıp AC enerji ${formatMwh(evalState.lostAcEnergyMwh)}`}
            >
                <title>
                    {`DC/AC ${formatRatio(evalState.dcAcRatio)}, %${evalState.cloudDepthPct} bulut (${formatHalfHour(evalState.cloudHour)})`}
                </title>
                <defs>
                    <pattern
                        id={hatchId}
                        width="8"
                        height="8"
                        patternUnits="userSpaceOnUse"
                        patternTransform="rotate(45)"
                    >
                        <line
                            x1="0"
                            y1="0"
                            x2="0"
                            y2="8"
                            className={styles.absorbedHatchStroke}
                        />
                    </pattern>
                </defs>

                <StaticClearSkyLayer dcAcRatio={evalState.dcAcRatio} />

                <path
                    d={evalState.deliveredAcAreaPath}
                    className={styles.deliveredAcArea}
                />

                {evalState.absorbedBandPath && (
                    <g data-testid="absorbed-band">
                        <path
                            d={evalState.absorbedBandPath}
                            className={styles.absorbedFill}
                        />
                        <path
                            d={evalState.absorbedBandPath}
                            fill={`url(#${hatchId})`}
                        />
                    </g>
                )}

                {evalState.acLossBandPath && (
                    <path
                        data-testid="ac-loss-band"
                        d={evalState.acLossBandPath}
                        className={styles.acLossFill}
                    />
                )}

                <path
                    data-testid="delivered-ac-path"
                    d={evalState.deliveredAcPath}
                    className={styles.deliveredAcPath}
                />

                {evalState.cloudDepthPct > 0 && (
                    <g
                        data-testid="cloud-indicator"
                        className={styles.cloudMarker}
                        style={
                            {
                                "--cloud-x": `${cloudOffsetX.toFixed(1)}px`,
                            } as CSSProperties
                        }
                    >
                        <line
                            x1={CLIP_LEFT}
                            y1={CLIP_TOP - 4}
                            x2={CLIP_LEFT}
                            y2={CLIP_BOTTOM}
                            className={styles.cloudGuideLine}
                        />
                        <path
                            d={`M${CLIP_LEFT - 20} ${CLIP_TOP - 8}a8 8 0 0 1 0-16 11 11 0 0 1 20-4 9 9 0 0 1 16 6 8 8 0 0 1 2 14Z`}
                            className={styles.cloudSilhouette}
                        />
                        <text
                            x={CLIP_LEFT}
                            y={CLIP_TOP + 12}
                            textAnchor="middle"
                            stroke="var(--paper)"
                            strokeWidth="5"
                            strokeLinejoin="round"
                            paintOrder="stroke"
                            className={styles.cloudTag}
                        >
                            {`%${evalState.cloudDepthPct} · ${formatHalfHour(evalState.cloudHour)}`}
                        </text>
                    </g>
                )}
            </svg>
        </div>
    );
}
