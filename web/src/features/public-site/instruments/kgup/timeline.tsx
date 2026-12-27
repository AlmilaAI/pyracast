import { Fragment } from "react";
import { linearScale } from "../drawing";
import { DragRange } from "../drag-range";
import { clock, deliveryHours, hourSpan } from "../gates";
import { dayMinutes, showsSales, type Plant, type Reading } from "./schedule";

const position = linearScale([-dayMinutes, dayMinutes - 1], [0, 100]);
const left = (minute: number) => position(minute) + "%";

export function Timeline({
    reading,
    plant,
    night,
    onHour,
    onTime,
}: {
    reading: Reading;
    plant: Plant;
    night: boolean;
    onHour: (hour: number) => void;
    onTime: (minute: number) => void;
}) {
    const { at, gates, hour, sunny, plan } = reading;
    const sales = showsSales(plant);
    const hours = night ? deliveryHours : sunny;
    return (
        <div>
            <div className="kgup-legend">
                {sales && <span>Satış</span>}
                <span className="kgup-plan">Plan</span>
                <span className="kgup-delivery">Teslim</span>
                <span className="kgup-past">Geçti</span>
            </div>
            <div className="kgup-plot">
                <div className="kgup-labels">
                    {hours.map((h) => (
                        <Fragment key={h}>
                            <noscript>
                                <span>{clock(h * 60)}</span>
                            </noscript>
                            <button
                                type="button"
                                aria-label={hourSpan(h)}
                                aria-pressed={hour === h}
                                onClick={() => onHour(h)}
                            >
                                {clock(h * 60)}
                            </button>
                        </Fragment>
                    ))}
                </div>
                <div className="kgup-axis">
                    <div className="kgup-pins" aria-hidden="true">
                        {[
                            [gates.offers, "GÖP"],
                            [gates.plan, "KGÜP"],
                            [gates.intradayOpen, "GİP"],
                        ].map(([time, label], i) => (
                            <span
                                key={label}
                                style={{
                                    left: left(Number(time)),
                                    top: i * 19,
                                }}
                            >
                                <b>{clock(Number(time))}</b> {label}
                            </span>
                        ))}
                    </div>
                    <div className="kgup-tracks" aria-hidden="true">
                        {hours.map((h) => {
                            const start = h * 60;
                            return (
                                <div
                                    key={h}
                                    data-selected={hour === h}
                                    data-past={at >= start - gates.planGate}
                                >
                                    {sales && (
                                        <>
                                            <i
                                                style={{
                                                    left: 0,
                                                    width: left(gates.offers),
                                                }}
                                            />
                                            <i
                                                style={{
                                                    left: left(
                                                        gates.intradayOpen,
                                                    ),
                                                    right:
                                                        100 -
                                                        position(
                                                            start -
                                                                gates.intradayGate,
                                                        ) +
                                                        "%",
                                                }}
                                            />
                                        </>
                                    )}
                                    <i
                                        className="kgup-plan"
                                        style={{
                                            left: left(gates.plan),
                                            right:
                                                100 -
                                                position(
                                                    plan.step === "frozen" &&
                                                        hour === h
                                                        ? at
                                                        : start -
                                                              gates.planGate,
                                                ) +
                                                "%",
                                        }}
                                    />
                                    <i
                                        className="kgup-delivery"
                                        style={{ left: left(start) }}
                                    />
                                </div>
                            );
                        })}
                        <div
                            className="kgup-shade"
                            style={{ width: left(at) }}
                        />
                        {plan.step === "frozen" && (
                            <div
                                className="kgup-lock"
                                style={{
                                    top:
                                        ((hours.indexOf(hour) + 0.5) /
                                            hours.length) *
                                            100 +
                                        "%",
                                }}
                            >
                                Kilitli
                            </div>
                        )}
                        {[gates.offers, gates.plan, gates.intradayOpen, 0].map(
                            (t) => (
                                <div
                                    key={t}
                                    className="kgup-tick"
                                    style={{ left: left(t) }}
                                />
                            ),
                        )}
                        <strong
                            className="kgup-handle"
                            style={{
                                left:
                                    "clamp(25px, " +
                                    left(at) +
                                    ", 100% - 25px)",
                            }}
                        >
                            {clock(at)}
                        </strong>
                    </div>
                    <div className="kgup-days">
                        <span>Önceki gün</span>
                        <span>Teslim günü</span>
                    </div>
                    <DragRange
                        label="Türkiye saati"
                        min={-dayMinutes}
                        max={dayMinutes - 1}
                        value={at}
                        valueText={
                            (at < 0 ? "Önceki gün " : "Teslim günü ") +
                            clock(at)
                        }
                        onChange={onTime}
                    />
                </div>
            </div>
        </div>
    );
}
