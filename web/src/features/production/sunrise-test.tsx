"use client";
import { useTranslations } from "next-intl";
import { useMemo } from "react";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import {
    evaluateDaylightSample,
    type DaylightSample,
    type TimestampEdge,
} from "./sunrise-test-model";

const { max } = Math;
const xOf = (f: number) => 12 + f * 576;
const f1 = (n: number) => n.toFixed(1);

export function SunriseTest({
    sample,
    job,
    edge,
    disabled,
    onSelect,
}: {
    sample: DaylightSample;
    job: components["schemas"]["ProductionImportOutput"];
    edge: TimestampEdge | undefined;
    disabled: boolean;
    onSelect?: (next: TimestampEdge) => void;
}) {
    const t = useTranslations("ProductionImport");
    const format = useFormat();
    const warnings = job.review.warnings;
    const a = useMemo(
        () =>
            evaluateDaylightSample(
                sample,
                edge ?? "start",
                warnings ?? [],
                job.timezone,
            ),
        [sample, edge, warnings, job.timezone],
    );
    if (!a) return null;

    const title = t("sunrise.title");
    const rise = format.clock(a.sunriseMs, job.timezone);
    const set = format.clock(a.sunsetMs, job.timezone);
    const day = format.longDay(a.day);
    const msg = t(
        `sunrise.${a.status === "aligned" ? "ok" : a.status === "wrong_edge" ? "flip" : "shift"}`,
        { day, rise, set },
    );
    const r = f1(xOf(a.sunriseFrac));
    const s = f1(xOf(a.sunsetFrac));
    let dayD = "";
    let leakD = "";
    for (const [sf, ef, val, leak] of a.points) {
        if (val <= 0) continue;
        const x1 = xOf(sf);
        const bar = `M${f1(x1)} 124V${f1(124 - (val / a.peak) * 110)}H${f1(max(x1 + 1.5, xOf(ef)))}V124Z`;
        if (leak) leakD += bar;
        else dayD += bar;
    }

    return (
        <div
            data-testid="sunrise-test"
            data-sunrise-status={a.status}
            className="import-panel"
            style={{
                background: "var(--white)",
                fontVariantNumeric: "tabular-nums",
            }}
        >
            <div className="import-sample">
                <h4>{title}</h4>
                <span>
                    {day} · {rise}–{set}
                </span>
            </div>
            <figure
                style={{ margin: 0, display: "grid", gap: "var(--space-2)" }}
            >
                <svg
                    role="img"
                    aria-label={`${title}, ${day}. ${msg}`}
                    viewBox="0 0 600 132"
                    width="100%"
                >
                    <path
                        d={`M12 8H${r}V124H12ZM${s} 8H588V124H${s}Z`}
                        fill="var(--neutral-53)"
                    />
                    <path d="M12 124H588" stroke="var(--line)" />
                    {dayD && (
                        <path
                            d={dayD}
                            fill="var(--teal-753)"
                            fillOpacity={0.32}
                            stroke="var(--teal-824)"
                        />
                    )}
                    {leakD && (
                        <path
                            data-leaking="true"
                            d={leakD}
                            fill="var(--red-586)"
                            fillOpacity={0.5}
                            stroke="var(--red-616)"
                        />
                    )}
                    <path
                        d={`M${r} 8V124M${s} 8V124`}
                        stroke="var(--amber-684)"
                        strokeDasharray="4 3"
                    />
                </svg>
                <div
                    aria-hidden="true"
                    data-testid="sunrise-axis"
                    style={{
                        position: "relative",
                        height: "1.25em",
                        fontSize: "12px",
                        lineHeight: 1.2,
                        color: "var(--muted)",
                    }}
                >
                    {a.ticks.map(([label, frac], i) => (
                        <span
                            key={label}
                            data-tick-frac={frac.toFixed(4)}
                            style={{
                                position: "absolute",
                                left: `${(2 + frac * 96).toFixed(2)}%`,
                                transform:
                                    i === 0
                                        ? undefined
                                        : i === a.ticks.length - 1
                                          ? "translateX(-100%)"
                                          : "translateX(-50%)",
                            }}
                        >
                            {label}
                        </span>
                    ))}
                </div>
                <figcaption
                    aria-live="polite"
                    className={a.status !== "aligned" ? "notice error" : "fine"}
                >
                    {msg}
                </figcaption>
            </figure>
            {onSelect && (
                <div className="button-group">
                    {(["start", "end"] as const).map((k) => (
                        <button
                            key={k}
                            type="button"
                            className={`button${edge === k ? "" : " secondary"}`}
                            aria-pressed={edge === k}
                            disabled={disabled}
                            onClick={() => onSelect(k)}
                        >
                            {t(k)}
                        </button>
                    ))}
                </div>
            )}
        </div>
    );
}
