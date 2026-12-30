"use client";
import { PriceSources } from "@/features/public-site/price-sources";
import { priceMessage } from "@/lib/content/price-message";

import { deviationPath } from "@/lib/deviation-metadata";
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
import { amountOf, lineOf, noticesOf, paymentOf, summaryOf } from "./texts";
import styles from "./page.module.css";

export type StageProps = {
    gateChanges: { from: string; gates: DeliveryGates | null }[];
    days: DayRange;
    examples: { id: string; label: string }[];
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
                {view.unconfirmed.hour && <span>kesinleşmedi</span>}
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
    return {
        value: view.texts[field],
        problem:
            problem === "priceOutOfRange"
                ? priceMessage(field, view.rules)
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
            <RuleDays />
            <div className={styles.bill} data-stale={view.stale} id="tutar">
                {seller && (
                    <div data-look="loss">
                        <span className={styles.key} data-look="loss">
                            {settlement.inGroup
                                ? "Dengesizlik (grup sınırı dışı)"
                                : "Enerji dengesizliği"}
                            {view.other && " · eşikli"}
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
            <Texts />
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

// Which day's rules price the hour; the prices stay when it changes.
function RuleDays() {
    const { view, act } = useCase();
    const enabled = useClientEnabled();
    return (
        <div className={styles.rules}>
            <p id="kural-gunu">Kurallar: {formatDay("tr", view.ruleDate)}</p>
            <div role="group" aria-labelledby="kural-gunu">
                {view.choices.map((choice) => (
                    <button
                        key={choice.year}
                        type="button"
                        disabled={!enabled}
                        aria-pressed={choice.pressed}
                        onClick={() =>
                            act({ type: "rules", year: choice.year })
                        }
                    >
                        <strong>{choice.year}</strong>{" "}
                        <span>
                            {choice.differs && "eşikli "}
                            {amountOf(choice.amount)}
                        </span>
                        {choice.differs && (
                            <>
                                {" "}
                                <span>
                                    eşiksiz {amountOf(choice.otherAmount)}
                                </span>{" "}
                                <span>kesinleşmedi</span>
                            </>
                        )}
                    </button>
                ))}
            </div>
        </div>
    );
}

// The plain 2027 formula has no register row of its own: [IMB27] in docs/MARKET.md.
const plainText =
    "https://www.resmigazete.gov.tr/eskiler/2025/01/20250121-3.htm";

// Both official readings, while they disagree on this hour's money.
function Texts() {
    const { view } = useCase();
    const { other, rules, loss, total, stale, settlement } = view;
    if (!other || stale) return null;
    const rows = [
        { name: "Eşikli", href: rules.formula.source.url, loss, total },
        { name: "Eşiksiz", href: plainText, ...other },
    ];
    return (
        <table className={styles.texts}>
            <caption>İki resmî metin · kesinleşmedi</caption>
            <thead>
                <tr>
                    <th scope="col">Metin</th>
                    <th scope="col">Dengesizlik</th>
                    {!settlement.inGroup && <th scope="col">Toplam</th>}
                </tr>
            </thead>
            <tbody>
                {rows.map((row) => (
                    <tr key={row.name}>
                        <th scope="row">
                            <a href={row.href}>{row.name}</a>
                        </th>
                        <td>{amountOf(row.loss)}</td>
                        {!settlement.inGroup && <td>{amountOf(row.total)}</td>}
                    </tr>
                ))}
            </tbody>
        </table>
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
    const { ruleDate } = view;
    const { kind, faults, inGroup } = plant;
    const threshold = ruleOn(book, "kupst.manyFaults", ruleDate);
    const highFaultRate = kupstRules(
        book,
        "licensed",
        true,
        ruleDate,
    )?.coefficient;
    const setPlant = (patch: Partial<Plant>) =>
        act({ type: "plant", plant: { ...plant, ...patch } });
    const problemOf = (day: string) =>
        dayProblem(day, days, (priced) => canPriceImbalance(book, priced));
    async function choose(chosen: string) {
        act({ type: "requestDay", day: chosen });
        if (problemOf(chosen)) return;
        const prices = await pricesOf(chosen);
        act({ type: "day", day: chosen, prices });
    }
    const date = view.requestedDay ?? day;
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
                {equal && (
                    <Labelled label={tr.fields.direction}>
                        {(control) => (
                            <select
                                {...control}
                                name="direction"
                                value={needsDirection ? "" : view.direction}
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
                {view.requestedDay === undefined && (
                    <PriceSources limits={view.rules} />
                )}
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
