"use client";

import { useState } from "react";
import { SettleWash, useSettleWash } from "../settle-wash";
import { Chart, figures, span, type Scenario, type StoryProps } from "./chart";

// Focus scrolls to where the sticky strip stands now, not to where it moves next.
function revealBill(bill: HTMLElement, focused: Element) {
    const strip = bill.parentElement!;
    if (
        (strip.dataset.page !== "3" ||
            // Keyboard only: a pointer must not have the page move under it.
            (bill.getBoundingClientRect().top < 0 &&
                focused.matches(":focus-visible"))) &&
        getComputedStyle(strip.parentElement!).position === "sticky"
    )
        bill.closest("section")!.scrollIntoView({ block: "end" });
}

export function Bill({ day, language, href, copy }: StoryProps) {
    const [scenario, choose] = useState<Scenario>("cloud");
    const [index, inspect] = useState(4);
    const { wash, trigger, clear, cancel } = useSettleWash();

    const { amount, number } = figures(language);
    const fault = scenario === "fault" || scenario === "revised";
    const rows = day.columns.map(({ costs }) => costs[scenario]);
    const difference = rows.reduce((sum, row) => sum + row.change, 0);
    const loss = rows.reduce((sum, row) => sum + row.loss, 0);
    const charge = rows.reduce((sum, row) => sum + row.charge, 0);
    const initialCharge = day.columns.reduce(
        (sum, c) => sum + c.costs.fault.charge,
        0,
    );
    const selected = day.columns[index]!;
    const cost = selected.costs[scenario];
    const cases = [
        ["short", "1 MWh " + copy.short],
        ["extra", "1 MWh " + copy.extra],
        ["cloud", copy.cloud, copy.briefCloud],
        ["fault", copy.fault, copy.briefFault],
    ] as const;

    return (
        <div
            id="hour-cost"
            className="day-bill"
            onFocus={(event) => revealBill(event.currentTarget, event.target)}
        >
            <div className="day-lead">
                <h2>
                    {copy.bill[0]} <em>{copy.bill[1]}</em>
                </h2>
                <div
                    aria-live="polite"
                    aria-atomic="true"
                    className="day-summary"
                >
                    <strong>
                        {number(Math.abs(difference))} MWh{" "}
                        {difference < 0 ? copy.short : copy.extra} ·{" "}
                        {amount(loss + charge)} TL
                    </strong>
                    <span>
                        {copy.imbalance} {amount(loss)} TL
                    </span>
                    <span className="solar-figure-wrap">
                        <SettleWash wash={wash} onClear={clear} />
                        KÜPST{" "}
                        {scenario === "revised" &&
                            amount(initialCharge) + " → "}
                        {amount(charge)} TL
                    </span>
                </div>
            </div>
            <Chart
                copy={copy}
                language={language}
                day={day}
                chapter="bill"
                scenario={scenario}
                inspect={inspect}
            />
            <div className="day-ledger">
                <div className="day-reading">
                    <strong>
                        {span(selected.hour)} ·{" "}
                        {amount(cost.loss + cost.charge)} TL
                    </strong>
                    <span>
                        PTF {number(selected.dayAheadPrice)} · SMF{" "}
                        {number(selected.systemMarginalPrice)} TL/MWh
                    </span>
                </div>
                <div
                    className="day-choices"
                    role="group"
                    aria-label={copy.cases}
                >
                    {cases.map(([id, name, brief]) => (
                        <button
                            key={id}
                            type="button"
                            aria-pressed={
                                id === "fault" ? fault : id === scenario
                            }
                            onClick={() => {
                                if (id === "fault" && fault) return;
                                cancel();
                                choose(id);
                            }}
                        >
                            {brief ? (
                                <>
                                    <span>{name}</span>
                                    <span>{brief}</span>
                                </>
                            ) : (
                                name
                            )}
                            <span className="day-context"> · {copy.cases}</span>
                        </button>
                    ))}
                </div>
                {fault && (
                    <div className="day-fault">
                        <p>
                            {copy.outage} {copy.unchanged}
                        </p>
                        <div
                            className="day-choices"
                            role="group"
                            aria-label={copy.after}
                        >
                            <strong>{copy.after}</strong>
                            {(["revised", "fault"] as const).map((id) => (
                                <button
                                    key={id}
                                    type="button"
                                    aria-pressed={scenario === id}
                                    onClick={() => {
                                        if (id === scenario) return;
                                        choose(id);
                                        trigger();
                                    }}
                                >
                                    {id === "revised" ? copy.lower : copy.keep}
                                </button>
                            ))}
                        </div>
                    </div>
                )}
                <p className="day-note">
                    {copy.note} {href && <a href={href}>{copy.calculator} ↗</a>}
                </p>
            </div>
        </div>
    );
}
