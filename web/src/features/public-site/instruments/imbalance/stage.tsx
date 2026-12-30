"use client";

import { deviationPath } from "@/lib/deviation-metadata";
import { useRef, useState } from "react";
import { decimal, percent } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import {
    canPriceImbalance,
    systemDirections,
    type SystemDirection,
} from "@/lib/imbalance";
import { kupstRules, plantKinds, type PlantKind } from "@/lib/kupst";
import { ruleOn, type Citation } from "@/lib/market-rules";
import {
    Labelled,
    NumberField,
    useClientEnabled,
} from "@/features/public-site/calculator-parts";
import tr from "@/features/public-site/imbalance-calculator.tr.json";
import plants from "@/features/public-site/kupst-calculator.tr.json";
import { Assumptions } from "../assumptions";
import { CaseChips } from "../case-chips";
import { dayProblem, type DayRange } from "../day-range";
import { clock, type DeliveryGates, hourSpan } from "../gates";
import { InlineNumber } from "../inline-number";
import kit from "../instrument.module.css";
import { pricesOf } from "../load-prices";
import { ResultStrip } from "../result-strip";
import { Share } from "../share";
import shared from "../stage.module.css";
import { WhoPays } from "../who-pays";
import { useCase } from "./case";
import {
    linkFields,
    toward,
    type Correction,
    type Plant,
    type View,
} from "./model";
import { Scene } from "./scene";
import {
    amountOf,
    lineOf,
    lira,
    noticesOf,
    paymentOf,
    summaryOf,
} from "./texts";
import styles from "./page.module.css";

export type StageProps = {
    gateChanges: { from: string; gates: DeliveryGates | null }[];
    days: DayRange;
    examples: { id: string; label: string }[];
    source: Pick<Citation["source"], "title" | "url">;
    period: string;
    kgupPath?: string;
};

function yearComparison({ yearDelta, is2027, settlement }: View) {
    if (!yearDelta)
        return is2027
            ? "2026 ile aynı tutar"
            : "2027'de de aynı tutar (kesinleşmedi)";
    const amount = lira(Math.abs(yearDelta));
    if (settlement.inGroup) {
        const change = yearDelta > 0 ? "artar" : "azalır";
        return `${is2027 ? "" : "2027 (kesinleşmedi) · "}Grup dışında hesaplanan maliyet ${amount} ${change}. Payınızı sözleşmeniz belirler.`;
    }
    const difference = `${amount} daha ${yearDelta > 0 ? "fazla" : "az"} ödersiniz`;
    return is2027
        ? `2026'ya göre ${difference}`
        : `2027'de ${difference} (kesinleşmedi)`;
}

export function Stage(props: StageProps) {
    const { view, act, opened } = useCase();
    return (
        <form
            aria-label="Bir saatin dengesizlik hesabı"
            className={shared.stage}
            data-stage=""
        >
            <Ask {...props} />
            <div className={shared.picture}>
                <Scene
                    key={opened}
                    view={view}
                    move={(value) =>
                        act({ type: "pull", field: "producedMwh", value })
                    }
                />
                <p className={styles.sceneKey} aria-hidden="true">
                    {view.seller && <span data-look="sale">Satış</span>}
                    <span data-look="plan">Üretim planı</span>
                    <span data-look="free">Tolerans</span>
                    <span data-look="charged">Ücretli fark</span>
                    {view.seller && <span data-look="loss">Dengesizlik</span>}
                    <span data-look="cost">KÜPST</span>
                </p>
                <CaseChips
                    label="Örnek gün, 12:00–13:00"
                    className={styles.days}
                    cases={props.examples}
                    selected={view.shown}
                    onSelect={(day) => act({ type: "ready", day })}
                />
                {view.yearDelta !== null && (
                    <div className={styles.yearRow}>
                        <div role="group" aria-label="Mevzuat yılı">
                            {([2026, 2027] as const).map((year) => (
                                <button
                                    key={year}
                                    type="button"
                                    aria-pressed={
                                        (year === 2027) === view.is2027
                                    }
                                    onClick={() =>
                                        act({ type: "ruleYear", year })
                                    }
                                >
                                    {year}
                                </button>
                            ))}
                        </div>
                        <span data-diff={view.yearDelta ? "" : undefined}>
                            {yearComparison(view)}
                        </span>
                    </div>
                )}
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
                <Corrections {...props} />
            </div>
            <div>
                {view.priced && !view.stale && (
                    <Share
                        title="Enerji dengesizliği ve KÜPST"
                        fields={linkFields(view)}
                        summary={summaryOf(view)}
                    />
                )}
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
            <a href={deviationPath.tr}>
                Günlük ve aylık sapma maliyetini hesapla →
            </a>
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

function Ask(props: StageProps) {
    const { view, act } = useCase();
    const { seller, settlement, loss, cost, total, plant, read } = view;
    const settle = () => act({ type: "settle" });
    const sale = useField("soldMwh");
    const plan = useField("planMwh");
    const made = useField("producedMwh");
    const notices = noticesOf(view);
    return (
        <div className={shared.ask}>
            <strong>{view.example ? "Örnek" : "Sizin hesabınız"}</strong>
            <p className={shared.sentence}>
                <select
                    id="imbalance-hour"
                    name="hour"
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
                        name="soldMwh"
                        label={tr.fields.soldMwh}
                        onSettle={settle}
                        {...sale}
                    />
                ) : (
                    <InlineNumber
                        key="plan"
                        name="planMwh"
                        label="Planladığınız üretim (MWh)"
                        onSettle={settle}
                        {...plan}
                    />
                )}{" "}
                MWh {seller ? "sattınız" : "planladınız"},{" "}
                <InlineNumber
                    name="producedMwh"
                    label={
                        seller
                            ? tr.fields.producedMwh
                            : "Gerçekleşen üretim (MWh)"
                    }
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
                                ? "Dengesizlik (grup sınırı dışı)"
                                : "Enerji dengesizliği"}
                        </span>
                        <output aria-label="Dengesizlik">
                            {amountOf(loss)}
                        </output>
                    </div>
                )}
                <div>
                    <span className={styles.key} data-look="cost">
                        Sapma bedeli (KÜPST)
                    </span>
                    <output aria-label="KÜPST">{amountOf(cost)}</output>
                </div>
                {total !== null && (
                    <div data-look="total">
                        <span>Toplam maliyet</span>
                        <output aria-label="Toplam">{amountOf(total)}</output>
                    </div>
                )}
            </div>
            {notices.length > 0 && (
                <div className={styles.note}>
                    {notices.map((notice) => (
                        <p key={notice}>{notice}</p>
                    ))}
                </div>
            )}
            <Settings {...props} />
            <WhoPays
                kind={plant.kind}
                inGroup={seller && plant.inGroup}
                abovePlan={read.producedMwh > read.planMwh}
            />
            <p className={shared.infoNote}>
                Bilgi amaçlıdır; kesin tutar EPİAŞ&apos;ın uzlaştırma
                bildirimindedir.
            </p>
            {props.kgupPath && (
                <a className={styles.heroNext} href={props.kgupPath}>
                    Hangi saat hâlâ düzeltilebilir? →
                </a>
            )}
            {seller && view.priced && !view.stale && (
                <details className={`${kit.fold} ${shared.compare}`}>
                    <summary>Uzlaştırma bildirimiyle karşılaştır</summary>
                    <p>{paymentOf(view)}</p>
                </details>
            )}
        </div>
    );
}

function Corrections({ gateChanges }: StageProps) {
    const { view, act } = useCase();
    const { seller, corrected, read, day, hour, stale } = view;
    const gates = gateChanges.find(({ from }) => from <= day)?.gates;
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
                    "Gün içi piyasa (GİP)",
                    gates.intradayGate,
                )}
                {button(
                    "plan",
                    "Planı",
                    read.planMwh,
                    "Üretim planı (KGÜP)",
                    gates.planGate,
                )}
            </div>
            <p>GİP&apos;te ödediğiniz veya aldığınız bedel hariçtir.</p>
        </div>
    );
}

function Settings({ days, source, period }: StageProps) {
    const { book, view, act } = useCase();
    const { plant, seller, day, priced, equal, needsDirection, read, stale } =
        view;
    const { kind, faults, inGroup } = plant;
    const threshold = ruleOn(book, "kupst.manyFaults", day);
    const highFaultRate = kupstRules(book, "licensed", true, day)?.coefficient;
    const [typed, setTyped] = useState<string>();
    const wanted = useRef("");
    const setPlant = (patch: Partial<Plant>) =>
        act({ type: "plant", plant: { ...plant, ...patch } });
    const problemOf = (day: string) =>
        dayProblem(day, days, (priced) => canPriceImbalance(book, priced));
    async function choose(chosen: string) {
        wanted.current = chosen;
        setTyped(chosen);
        if (problemOf(chosen)) return;
        const prices = await pricesOf(chosen);
        if (wanted.current !== chosen) return;
        act({ type: "day", day: chosen, prices });
        setTyped(undefined);
    }
    const date = typed ?? day;
    const ptf = useField("dayAheadPrice");
    const smf = useField("systemMarginalPrice");
    const plan = useField("planMwh");
    const hasPrices = (priced || needsDirection) && !stale;
    return (
        <Assumptions
            day={day}
            dayAheadPrice={hasPrices ? read.dayAheadPrice : undefined}
            systemMarginalPrice={
                hasPrices ? read.systemMarginalPrice : undefined
            }
            missingPrices={!hasPrices && !stale}
            assumedPrices={!view.known && hasPrices}
            plantName={plants.kinds[kind].name}
            faults={
                kind === "licensed" && faults
                    ? threshold
                        ? `${decimal(threshold.value)}+ arıza`
                        : "sık arıza"
                    : undefined
            }
            inGroup={seller && inGroup}
            saleEqualsPlan={seller && view.texts.planMwh === view.texts.soldMwh}
        >
            <fieldset
                className={shared.settings}
                disabled={!useClientEnabled()}
            >
                <Labelled
                    label={tr.fields.day}
                    hint={formatDay("tr", day)}
                    problem={problemOf(date)}
                >
                    {(control) => (
                        <input
                            {...control}
                            name="day"
                            type="date"
                            value={date}
                            min={days.start}
                            max={days.end}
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
                    <NumberField
                        name="dayAheadPrice"
                        label={tr.fields.dayAheadPrice}
                        {...ptf}
                    />
                    <NumberField
                        name="systemMarginalPrice"
                        label={tr.fields.systemMarginalPrice}
                        {...smf}
                    />
                </div>
                {equal && !stale && (
                    <Labelled label={tr.fields.direction}>
                        {(control) => (
                            <select
                                {...control}
                                name="direction"
                                value={needsDirection ? "" : read.direction}
                                onChange={(event) =>
                                    act({
                                        type: "direction",
                                        direction: event.target
                                            .value as SystemDirection,
                                    })
                                }
                            >
                                <option value="" disabled>
                                    Seçin
                                </option>
                                {systemDirections.map((direction) => (
                                    <option key={direction} value={direction}>
                                        {tr.directions[direction]}
                                    </option>
                                ))}
                            </select>
                        )}
                    </Labelled>
                )}
                <p>
                    {priced || equal ? (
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
                            name="plantKind"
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
                {seller && (
                    <NumberField
                        name="plan"
                        label="Üretim planı (KGÜP, MWh)"
                        {...plan}
                    />
                )}
                {seller && (
                    <label className={shared.check}>
                        <input
                            id="imbalance-group"
                            name="inGroup"
                            type="checkbox"
                            checked={inGroup}
                            onChange={(event) =>
                                setPlant({ inGroup: event.target.checked })
                            }
                        />
                        {tr.groupToggle} ({percent(view.rules.groupLimit.value)}{" "}
                        sınırı içinde mahsuplaşır)
                    </label>
                )}
                {seller && inGroup && (
                    <p>Hesap, şebekeden çekişi olmayan santral içindir.</p>
                )}
                {kind === "licensed" && threshold && (
                    <label className={shared.check}>
                        <input
                            id="imbalance-faults"
                            name="faults"
                            type="checkbox"
                            checked={faults}
                            onChange={(event) =>
                                setPlant({ faults: event.target.checked })
                            }
                        />
                        Bu ay bu üretim biriminde en az{" "}
                        {decimal(threshold.value)} arıza kaydı var
                        {highFaultRate
                            ? ` (KÜPST katsayısı ${percent(highFaultRate.value)} olur)`
                            : ""}
                    </label>
                )}
                {seller && (
                    <p>Talimat ve frekans hizmeti olmayan saat içindir.</p>
                )}
                {!seller && <p>{plants.kinds[kind].note}</p>}
            </fieldset>
        </Assumptions>
    );
}
