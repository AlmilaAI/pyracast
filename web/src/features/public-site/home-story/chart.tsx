import type { PublicLanguage } from "../home-copy";
import type { PricedDay } from "../hour-cost";
import type { storyCopy } from "./copy";

export type Scenario = keyof PricedDay["columns"][number]["costs"];
export type StoryProps = {
    language: PublicLanguage;
    copy: (typeof storyCopy)[PublicLanguage];
    day: PricedDay;
    href?: string;
};

export function figures(language: PublicLanguage) {
    const locale = language === "tr" ? "tr-TR" : "en-GB";
    function format(options: Intl.NumberFormatOptions) {
        const formatter = new Intl.NumberFormat(locale, options);
        return (value: number) => formatter.format(value);
    }
    return {
        amount: format({ maximumFractionDigits: 0 }),
        number: format({ maximumFractionDigits: 2 }),
        energy: format({ minimumFractionDigits: 2, maximumFractionDigits: 2 }),
        signed: format({ signDisplay: "exceptZero", maximumFractionDigits: 2 }),
    };
}

// Allocate the rounded total by largest remainder, with ties going to imbalance.
export function roundedCost(loss: number, charge: number) {
    const sum = Math.round(loss + charge);
    const left = sum - Math.floor(loss) - Math.floor(charge);
    const imbalance =
        Math.floor(loss) +
        Number(left === 2 || (left === 1 && loss % 1 >= charge % 1));
    return { sum, loss: imbalance, charge: sum - imbalance };
}

export function span(hour: number) {
    return String(hour).padStart(2, "0") + ":00–" + (hour + 1) + ":00";
}

type ChartProps = StoryProps &
    (
        | { chapter: "forecast" | "plan" | "weather" }
        | {
              chapter: "bill";
              scenario: Scenario;
              inspect: (index: number) => void;
          }
    );

const pct = (value: number) => value * 100 + "%";

export function Chart(props: ChartProps) {
    const { day, language, chapter, copy } = props;

    const { amount, energy, signed, number } = figures(language);
    const bill = chapter === "bill";
    const produced = bill || chapter === "weather";
    const scenario = bill ? props.scenario : "cloud";
    const label = produced
        ? copy.output
        : chapter === "plan"
          ? copy.planned
          : copy.current;
    const limit =
        Math.max(...day.columns.map((c) => c.soldMwh)) +
        (scenario === "extra" ? 1 : 0);
    return (
        <div className="day-chart">
            <div className="day-labels">
                <span>{label} · MWh</span>
                {chapter !== "forecast" && (
                    <span>
                        {copy.sale}
                        {scenario !== "revised" && " = KGÜP"}
                    </span>
                )}
                {scenario === "revised" && <span>KGÜP</span>}
            </div>
            <div className="day-columns">
                {day.columns.map(
                    (
                        {
                            hour,
                            soldMwh,
                            costs,
                            dayAheadPrice,
                            systemMarginalPrice,
                        },
                        index,
                    ) => {
                        const { change, loss, charge } = costs[scenario];
                        const rounded = roundedCost(loss, charge);
                        const delta = produced ? change : 0;
                        const output = soldMwh + delta;
                        const revised =
                            scenario === "revised" && hour > 11 && delta !== 0;
                        const top = Math.max(output, soldMwh);
                        const next = day.columns[index + 1]?.soldMwh ?? soldMwh;
                        return (
                            <div key={hour} className="day-column">
                                <div className="day-energy" aria-hidden={bill}>
                                    <b style={{ bottom: pct(top / limit) }}>
                                        {energy(top)}
                                    </b>
                                    <div
                                        className={
                                            produced
                                                ? "day-output"
                                                : "day-forecast"
                                        }
                                        style={{ height: pct(output / limit) }}
                                    />
                                    {delta !== 0 && (
                                        <span
                                            className={
                                                delta < 0
                                                    ? "day-gap"
                                                    : "day-extra"
                                            }
                                            style={{
                                                height: pct(
                                                    Math.abs(delta) / limit,
                                                ),
                                                bottom: pct(
                                                    Math.min(output, soldMwh) /
                                                        limit,
                                                ),
                                            }}
                                        >
                                            {signed(delta)}
                                        </span>
                                    )}
                                    {chapter !== "forecast" && (
                                        <>
                                            <i
                                                style={{
                                                    bottom: pct(
                                                        soldMwh / limit,
                                                    ),
                                                }}
                                            />
                                            <i
                                                className="day-join"
                                                style={{
                                                    bottom: pct(
                                                        Math.min(
                                                            soldMwh,
                                                            next,
                                                        ) / limit,
                                                    ),
                                                    height: pct(
                                                        Math.abs(
                                                            soldMwh - next,
                                                        ) / limit,
                                                    ),
                                                }}
                                            />
                                        </>
                                    )}
                                    {revised && (
                                        <i
                                            className="day-revised"
                                            style={{
                                                bottom: pct(output / limit),
                                            }}
                                        />
                                    )}
                                    <time>{String(hour).padStart(2, "0")}</time>
                                </div>
                                {bill && (
                                    <>
                                        <div
                                            className="day-money"
                                            data-cost-hour={hour}
                                            aria-hidden="true"
                                        >
                                            {index === 0 && (
                                                <span className="day-unit">
                                                    TL
                                                </span>
                                            )}
                                            <i
                                                style={{
                                                    height: pct(
                                                        loss / day.scale,
                                                    ),
                                                }}
                                            />
                                            <i
                                                style={{
                                                    height: pct(
                                                        charge / day.scale,
                                                    ),
                                                }}
                                            />
                                            <b>{amount(rounded.sum)}</b>
                                        </div>
                                        <span
                                            className="day-description"
                                            id={`story-hour-${hour}`}
                                        >
                                            {[
                                                span(hour),
                                                `${copy.sale} ${energy(soldMwh)} MWh`,
                                                `KGÜP ${energy(revised ? output : soldMwh)} MWh`,
                                                `${copy.output} ${energy(output)} MWh`,
                                                `${copy.difference} ${signed(delta)} MWh`,
                                                `${copy.imbalance} ${amount(rounded.loss)} TL`,
                                                `KÜPST ${amount(rounded.charge)} TL`,
                                                `${amount(rounded.sum)} TL`,
                                                `PTF ${number(dayAheadPrice)}`,
                                                `SMF ${number(systemMarginalPrice)} TL/MWh`,
                                            ].join(", ")}
                                        </span>
                                        <button
                                            type="button"
                                            onFocus={() => props.inspect(index)}
                                            onClick={() => props.inspect(index)}
                                            aria-labelledby={`story-hour-${hour}`}
                                        />
                                    </>
                                )}
                            </div>
                        );
                    },
                )}
            </div>
        </div>
    );
}
