import type { CSSProperties } from "react";
import { formatDay } from "@/lib/format/time";
import { DragRange } from "../drag-range";
import { linearScale } from "../drawing";
import { clock, hourSpan } from "../gates";
import kit from "../instrument.module.css";
import { answerText, type View } from "./model";
import styles from "./page.module.css";

const vars = (values: Record<string, number>) => values as CSSProperties;
const ridge =
    "M0 122l64 -24 37 27 79 -43 70 42 104 -74 29 19 68 -24 27 8 35 -17 52 31 32 12 34 5 87 -38 62 30 20 -4v138H0Z";

// The daylight of the delivery day: the sun stands at the shown minute, a
// column empties as the gates of its hour close behind it.
export function Day({
    view,
    pick,
}: {
    view: View;
    pick: (hour: number) => void;
}) {
    const { sunny, hours, hour, at, day, tomorrow, daylight } = view;
    const first = sunny[0]!;
    const last = sunny.at(-1)!;
    const count = sunny.length;
    const crowded = count > 13;
    const place = linearScale([first * 60, last * 60 + 60], [0, 100]);
    const fallbackHeight = (pct: number) => Math.sin((Math.PI * pct) / 100);
    const now = Number(place(at).toFixed(2));
    const presentSeen = now > 0 && now < 100;
    const sunSeen = daylight
        ? at >= daylight.rise && at <= daylight.set
        : presentSeen;
    const sunUp = daylight
        ? Math.sin(
              Math.PI *
                  Math.min(
                      1,
                      Math.max(
                          0,
                          (at - daylight.rise) /
                              Math.max(1, daylight.set - daylight.rise),
                      ),
                  ),
          )
        : fallbackHeight(Math.min(100, Math.max(0, now)));
    const x = Math.min(100, Math.max(0, now));
    const lit = sunny.includes(hour);
    const lean =
        (Math.atan((50 - place(hour * 60 - 30)) / 100) * 180) / Math.PI;
    return (
        <div
            className={styles.day}
            style={vars({ "--count": count, "--now": x })}
        >
            <div className={styles.scene}>
                <div className={styles.sky} aria-hidden="true">
                    <svg viewBox="0 0 800 210" preserveAspectRatio="none">
                        <path d={ridge} />
                    </svg>
                    <i
                        className={`${styles.sun} ${kit.walk}`}
                        style={vars({ "--up": Number(sunUp.toFixed(3)) })}
                        data-seen={sunSeen}
                    />
                </div>
                <b className={styles.date} aria-hidden="true">
                    {view.today ? "Bugün, " : tomorrow ? "Yarın, " : ""}
                    {formatDay("tr", day)}
                    {daylight ? ` · ${daylight.place}` : ""}
                </b>
                <ol className={styles.columns} aria-hidden="true">
                    {hours.map(({ id, sale, plan, weight }) => (
                        <li
                            key={id}
                            data-active={id === hour}
                            style={vars({
                                "--tall":
                                    weight !== undefined
                                        ? weight
                                        : Math.round(
                                              100 *
                                                  (0.16 +
                                                      0.84 *
                                                          fallbackHeight(
                                                              place(
                                                                  id * 60 + 30,
                                                              ),
                                                          )),
                                          ),
                                "--shut": sale ? 0 : plan ? 50 : 100,
                            })}
                        >
                            <span>
                                <i />
                            </span>
                            <b
                                data-quiet={
                                    crowded && id % 2 > 0 && id !== hour
                                }
                            >
                                {clock(id * 60).slice(0, 2)}
                            </b>
                        </li>
                    ))}
                </ol>
                <i
                    className={`${styles.present} ${kit.walk}`}
                    data-seen={presentSeen}
                    aria-hidden="true"
                />
                <DragRange
                    label="Teslim saati"
                    min={first}
                    max={last}
                    value={lit ? hour : first}
                    valueText={
                        lit
                            ? `${hourSpan(hour)}: ${answerText(view)}`
                            : "Gece saati seçili"
                    }
                    onChange={pick}
                    className={styles.hours}
                />
            </div>
            <svg
                className={styles.lens}
                viewBox="0 0 100 100"
                preserveAspectRatio="none"
                aria-hidden="true"
                data-seen={lit}
            >
                <path
                    className={kit.walk}
                    style={vars({ "--lean": Number(lean.toFixed(2)) })}
                    d={`M${50 - 150 / count} 0 0 100H100L${50 + 150 / count} 0`}
                />
            </svg>
        </div>
    );
}
