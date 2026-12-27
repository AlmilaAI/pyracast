"use client";

import { useRef, useState } from "react";
import { decimal } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import {
    canPriceImbalance,
    systemDirections,
    type SystemDirection,
} from "@/lib/imbalance";
import { plantKinds, type PlantKind } from "@/lib/kupst";
import { ruleOn, type Citation } from "@/lib/market-rules";
import {
    Labelled,
    NumberField,
    useClientEnabled,
} from "@/features/public-site/calculator-parts";
import tr from "@/features/public-site/imbalance-calculator.tr.json";
import plants from "@/features/public-site/kupst-calculator.tr.json";
import { CaseChips } from "../case-chips";
import { clock, gatesOf, hourSpan } from "../gates";
import { InlineNumber } from "../inline-number";
import kit from "../instrument.module.css";
import { pricesOf } from "../load-prices";
import { ResultStrip } from "../result-strip";
import { Share } from "../share";
import shared from "../stage.module.css";
import { useCase } from "./case";
import {
    linkFields,
    readyDays,
    toward,
    type Correction,
    type Plant,
    type View,
} from "./model";
import { Scene } from "./scene";
import { amountOf, lineOf, noticesOf, priceNote, summaryOf } from "./texts";
import styles from "./page.module.css";

export type StageProps = {
    start: string;
    end: string;
    source: Pick<Citation["source"], "title" | "url">;
    period: string;
    kgupPath?: string;
};

export function Stage(props: StageProps) {
    const { view, act, opened } = useCase();
    return (
        <form
            aria-label="Bir saatin dengesizlik hesabı"
            className={shared.stage}
            data-stage=""
        >
            <Ask />
            <div className={shared.picture}>
                <Scene
                    key={opened}
                    view={view}
                    move={(value) =>
                        act({ type: "pull", field: "producedMwh", value })
                    }
                />
                <CaseChips
                    label="Örnek gün, 12:00–13:00"
                    className={styles.days}
                    cases={readyDays}
                    selected={view.shown === "own" ? null : view.shown}
                    onSelect={(day) => act({ type: "ready", day })}
                />
                {view.hasOwn && (
                    <CaseChips
                        label="Sizin değerleriniz"
                        className={styles.own}
                        cases={[{ id: "own", label: "Sizin saatiniz" }]}
                        selected={view.shown}
                        onSelect={() => act({ type: "own" })}
                    />
                )}
                <p className={styles.line}>{lineOf(view)}</p>
                <Corrections kgupPath={props.kgupPath} />
            </div>
            <div>
                <Settings {...props} />
                <Share
                    title="Enerji dengesizliği ve KÜPST"
                    fields={linkFields(view)}
                    summary={summaryOf(view)}
                />
            </div>
            <ResultStrip result="tutar" until="nasil-hesaplanir">
                <span>{view.label}</span>
                {view.seller && (
                    <strong data-look="loss" className={styles.key}>
                        {amountOf(view.loss)}
                    </strong>
                )}
                <strong data-look="cost" className={styles.key}>
                    {amountOf(view.cost)}
                </strong>
            </ResultStrip>
        </form>
    );
}

function useField(field: keyof View["texts"]) {
    const { view, act } = useCase();
    const problem = view.problems[field];
    const { priceFloor, priceCeiling } = view.rules;
    return {
        value: view.texts[field],
        problem:
            problem === "priceOutOfRange"
                ? `${decimal(priceFloor.value)} ile ${decimal(priceCeiling.value)} TL/MWh arasında bir fiyat girin.`
                : problem === "negativePlan" || problem === "negativeProduction"
                  ? plants.problems[problem]
                  : problem && tr.problems[problem],
        onChange: (value: string) => act({ type: "field", field, value }),
    };
}

function Ask() {
    const { view, act } = useCase();
    const { seller, settlement, loss, cost, total } = view;
    const settle = () => act({ type: "settle" });
    const sale = useField("soldMwh");
    const plan = useField("planMwh");
    const made = useField("producedMwh");
    return (
        <div className={shared.ask}>
            <p className={shared.sentence}>
                <select
                    aria-label="Saat"
                    className={kit.inlineSelect}
                    value={view.hour}
                    onChange={(event) =>
                        act({ type: "hour", hour: Number(event.target.value) })
                    }
                >
                    {view.hours.map((hour) => (
                        <option key={hour} value={hour}>
                            {hourSpan(hour)}
                        </option>
                    ))}
                </select>{" "}
                için{" "}
                {seller ? (
                    <InlineNumber
                        key="sale"
                        label={tr.fields.soldMwh}
                        onSettle={settle}
                        {...sale}
                    />
                ) : (
                    <InlineNumber
                        key="plan"
                        label="Plan (MWh)"
                        onSettle={settle}
                        {...plan}
                    />
                )}{" "}
                MWh {seller ? "sattınız" : "planladınız"},{" "}
                <InlineNumber
                    label={seller ? tr.fields.producedMwh : "Üretim (MWh)"}
                    onSettle={settle}
                    {...made}
                />{" "}
                MWh ürettiniz.
            </p>
            <div className={styles.bill} data-stale={view.stale} id="tutar">
                {seller && (
                    <div data-look="loss">
                        <span className={styles.key} data-look="loss">
                            {settlement.inGroup
                                ? "Dengesizlik, grup sınırı dışı"
                                : "Dengesizlik"}
                        </span>
                        <output aria-label="Dengesizlik">
                            {amountOf(loss)}
                        </output>
                    </div>
                )}
                <div>
                    <span className={styles.key} data-look="cost">
                        KÜPST
                    </span>
                    <output aria-label="KÜPST">{amountOf(cost)}</output>
                </div>
                {total !== null && (
                    <div data-look="total">
                        <span>Toplam</span>
                        <output aria-label="Toplam">{amountOf(total)}</output>
                    </div>
                )}
            </div>
            <div className={styles.note}>
                <p>{priceNote(view)}</p>
                {noticesOf(view).map((notice) => (
                    <p key={notice}>{notice}</p>
                ))}
            </div>
        </div>
    );
}

function Corrections({ kgupPath }: Pick<StageProps, "kgupPath">) {
    const { book, view, act } = useCase();
    const { seller, corrected, read, day, hour, stale } = view;
    const gates = gatesOf(book, day);
    if (!gates || !seller) return null;
    const enabled = !stale && read.producedMwh >= 0;
    const button = (
        what: Correction,
        name: string,
        now: number,
        market: string,
        gate: number,
    ) => {
        const done = what in corrected;
        return (
            <button
                type="button"
                aria-pressed={done}
                disabled={!done && (!enabled || now === read.producedMwh)}
                onClick={() => act({ type: "correct", what })}
            >
                {`${name} ${toward(done ? now : read.producedMwh)} çek\n${market}, son ${clock(hour * 60 - gate)}`}
            </button>
        );
    };
    return (
        <div className={`${styles.corrections} ${kit.controls}`}>
            <p id="duzeltme">
                <strong>Zamanında düzeltseydiniz</strong>
            </p>
            <div role="group" aria-labelledby="duzeltme">
                {button(
                    "sale",
                    "Satışı",
                    read.soldMwh,
                    "GİP",
                    gates.intradayGate,
                )}
                {button("plan", "Planı", read.planMwh, "KGÜP", gates.planGate)}
            </div>
            <p>
                GİP'te ödediğiniz veya aldığınız bedel hariçtir.{" "}
                {kgupPath && (
                    <a href={kgupPath}>{"Şu anda hangi saat açık?\u00a0→"}</a>
                )}
            </p>
        </div>
    );
}

function Settings({ start, end, source, period }: StageProps) {
    const { book, view, act } = useCase();
    const { plant, seller, day, priced, known, read, stale } = view;
    const { kind, faults, inGroup } = plant;
    const threshold = ruleOn(book, "kupst.manyFaults", day);
    const [typed, setTyped] = useState<string>();
    const wanted = useRef("");
    const setPlant = (patch: Partial<Plant>) =>
        act({ type: "plant", plant: { ...plant, ...patch } });
    async function choose(chosen: string) {
        wanted.current = chosen;
        setTyped(chosen);
        if (chosen < start || chosen > end || !canPriceImbalance(book, chosen))
            return;
        const prices = await pricesOf(chosen);
        if (wanted.current !== chosen) return;
        act({ type: "day", day: chosen, prices });
        setTyped(undefined);
    }
    const date = typed ?? day;
    const outside = date < start || date > end;
    const ptf = useField("dayAheadPrice");
    const smf = useField("systemMarginalPrice");
    const plan = useField("planMwh");
    return (
        <details className={`${kit.fold} ${kit.controls}`}>
            <summary>Fiyatı, tarihi ve santrali değiştir</summary>
            <fieldset
                className={shared.settings}
                disabled={!useClientEnabled()}
            >
                <Labelled
                    label={tr.fields.day}
                    hint={formatDay("tr", day)}
                    problem={
                        outside
                            ? `${date > end ? "Bu dönemin hesabı henüz yok. " : ""}${formatDay("tr", start)} – ${formatDay("tr", end)} arasında bir gün seçin.`
                            : !canPriceImbalance(book, date)
                              ? "Bu dönemin oranı henüz açıklanmadı."
                              : undefined
                    }
                >
                    {(control) => (
                        <input
                            {...control}
                            type="date"
                            value={date}
                            min={start}
                            max={end}
                            onChange={(event) =>
                                void choose(event.target.value)
                            }
                        />
                    )}
                </Labelled>
                <div
                    className={shared.prices}
                    onBlur={() => act({ type: "settle" })}
                >
                    <NumberField label={tr.fields.dayAheadPrice} {...ptf} />
                    <NumberField
                        label={tr.fields.systemMarginalPrice}
                        {...smf}
                    />
                </div>
                {priced &&
                    !known &&
                    !stale &&
                    read.dayAheadPrice === read.systemMarginalPrice && (
                        <Labelled label={tr.fields.direction}>
                            {(control) => (
                                <select
                                    {...control}
                                    value={read.direction}
                                    onChange={(event) =>
                                        act({
                                            type: "direction",
                                            direction: event.target
                                                .value as SystemDirection,
                                        })
                                    }
                                >
                                    {systemDirections.map((direction) => (
                                        <option
                                            key={direction}
                                            value={direction}
                                        >
                                            {tr.directions[direction]}
                                        </option>
                                    ))}
                                </select>
                            )}
                        </Labelled>
                    )}
                <p>
                    {priced ? (
                        <>{period} fiyatları tarihle gelir. </>
                    ) : (
                        <strong>
                            Bu günün fiyatı burada yok. PTF ve SMF'yi
                            girin.{" "}
                        </strong>
                    )}
                    <a href={source.url}>{source.title}</a>
                </p>
                <Labelled label="Santral türü">
                    {(control) => (
                        <select
                            {...control}
                            value={kind}
                            onChange={(event) =>
                                setPlant({
                                    kind: event.target.value as PlantKind,
                                    faults: false,
                                })
                            }
                        >
                            {plantKinds.map((key) => (
                                <option key={key} value={key}>
                                    {plants.kinds[key].name}
                                </option>
                            ))}
                        </select>
                    )}
                </Labelled>
                {seller && <NumberField label="KGÜP (MWh)" {...plan} />}
                {seller && (
                    <label className={shared.check}>
                        <input
                            type="checkbox"
                            checked={inGroup}
                            onChange={(event) =>
                                setPlant({ inGroup: event.target.checked })
                            }
                        />
                        {tr.groupToggle}
                    </label>
                )}
                {kind === "licensed" && threshold && (
                    <label className={shared.check}>
                        <input
                            type="checkbox"
                            checked={faults}
                            onChange={(event) =>
                                setPlant({ faults: event.target.checked })
                            }
                        />
                        Bu ay birimde en az {decimal(threshold.value)} arıza
                        kaydı var
                    </label>
                )}
                {!seller && <p>{plants.kinds[kind].note}</p>}
            </fieldset>
        </details>
    );
}
