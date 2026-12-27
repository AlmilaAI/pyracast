"use client";

import { useState } from "react";
import { energy, percent } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import {
    imbalanceRules,
    systemDirections,
    type SystemDirection,
} from "@/lib/imbalance";
import { plantKinds, type PlantKind } from "@/lib/kupst";
import { ruleOn, type MarketRuleBook } from "@/lib/market-rules";
import { NumberField, Labelled } from "@/features/public-site/calculator-parts";
import tr from "@/features/public-site/imbalance-calculator.tr.json";
import plants from "@/features/public-site/kupst-calculator.tr.json";
import { formatInputNumber } from "@/features/public-site/number-input";
import { CaseActions, useCaseFragment } from "../case-actions";
import { CaseChips } from "../case-chips";
import { StepRows } from "../step-rows";
import { deliveryHours, gatesOf, hourSpan } from "../gates";
import { Correction } from "./correction";
import { Mountain } from "./mountain";
import { History } from "./history";
import {
    yearView,
    breakdown,
    directionOf,
    onSide,
    perUnit,
    prices,
    readFields,
    restore,
    sells,
    tl,
    type Fields,
    type Result,
} from "./model";
import css from "./page.module.css";

type Props = { rules: MarketRuleBook; day: string };

const first = prices("2026-12-10");
const ceiling = prices("2026-12-10", 8);
const cases = [
    { label: "Sistem açığı · 10 Aralık", data: first },
    { label: "Sistem fazlası · 13 Aralık", data: prices("2026-12-13") },
    { label: "Fiyat sıfır · 20 Aralık", data: prices("2026-12-20") },
    { label: "Tavan fiyat · 10 Aralık 08:00", data: ceiling },
];

export function Calculator(props: Props) {
    const params = useCaseFragment();
    return <Workspace key={params?.toString()} {...props} params={params} />;
}

function Workspace({
    day,
    rules,
    params,
}: Props & { params: URLSearchParams | null }) {
    const [fields, set] = useState(() =>
        restore(
            params,
            {
                ...first,
                day,
                producedMwh: "8",
                soldMwh: "10",
                plan: "10",
                plant: "licensed",
                group: 0,
                linked: 1,
                faults: 0,
            },
            rules,
        ),
    );
    const { result, problems } = readFields(fields, rules);
    const current = result && { result, fields };
    // The last valid result stays on screen, dimmed, while a value is typed.
    const [kept, setKept] = useState(current);
    const shown = current ?? kept;
    const stale = !current;
    const gates = shown && gatesOf(rules, shown.fields.day);
    const [compare, setCompare] = useState(false);
    const update = (patch: Partial<Fields>) => {
        if (current) setKept(current);
        set({ ...fields, ...patch });
    };
    const faultRule = ruleOn(rules, "kupst.manyFaults", fields.day);
    const selected = cases.findIndex(({ data }) =>
        Object.entries(data).every(
            ([key, v]) => fields[key as keyof Fields] === v,
        ),
    );
    const jump = (patch: Partial<Fields>) => {
        update(patch);
        document.getElementById("hesapla")!.scrollIntoView();
    };
    const { label, compareWith, provisional } = yearView(fields.day);
    const details = shown && breakdown(shown.fields, shown.result);
    const plant = plants.kinds[fields.plant];
    const seller = sells(fields.plant);
    const other =
        compare && shown
            ? readFields({ ...shown.fields, day: compareWith }, rules).result
            : undefined;
    return (
        <div className={css.instrument}>
            <form
                aria-label="Kendi saatinizin dengesizlik tutarını hesaplayın"
                data-stale={stale}
                onSubmit={(e) => e.preventDefault()}
            >
                {shown && details ? (
                    <ResultView
                        result={shown.result}
                        seller={sells(shown.fields.plant)}
                        name={details.outside}
                        move={(v) =>
                            update({ producedMwh: formatInputNumber(v) })
                        }
                    />
                ) : (
                    <p role="alert">{Object.values(problems)[0]}</p>
                )}
                <noscript>
                    <p>
                        Örnek hesap · {formatDay("tr", fields.day, "long")} ·{" "}
                        {hourSpan(fields.hour)} · PTF {fields.dayAheadPrice}{" "}
                        TL/MWh · SMF {fields.systemMarginalPrice} TL/MWh ·{" "}
                        {tr.directions[directionOf(fields)]} · {plant.name}
                    </p>
                </noscript>
                <CaseChips
                    label="Örnek saat"
                    className={css.cases}
                    cases={cases.map(({ label }, id) => ({ id, label }))}
                    selected={selected}
                    onSelect={(i) => update(cases[i]!.data)}
                />
                <div className={css.fields}>
                    {(
                        [
                            "producedMwh",
                            "soldMwh",
                            "dayAheadPrice",
                            "systemMarginalPrice",
                        ] as const
                    ).map((key) => (
                        <NumberField
                            key={key}
                            label={
                                seller
                                    ? tr.fields[key]
                                    : key === "soldMwh"
                                      ? "Plan (MWh)"
                                      : key === "producedMwh"
                                        ? "Üretim (MWh)"
                                        : tr.fields[key]
                            }
                            value={fields[key]}
                            problem={problems[key]}
                            onChange={(v) => update({ [key]: v })}
                        />
                    ))}
                    <label>
                        Sistem yönü
                        <select
                            value={directionOf(fields)}
                            onChange={(e) => {
                                const direction = e.target
                                    .value as SystemDirection;
                                update({
                                    direction,
                                    systemMarginalPrice: onSide(
                                        direction,
                                        fields.dayAheadPrice,
                                        fields.systemMarginalPrice,
                                    ),
                                });
                            }}
                        >
                            {systemDirections.map((d) => (
                                <option key={d} value={d}>
                                    {tr.directions[d]}
                                </option>
                            ))}
                        </select>
                    </label>
                </div>
                {fields.plant !== "licensed" && <p>{plant.note}</p>}
                {!seller && (
                    <p>
                        Lisanssız GES piyasada satış yapamaz. Dengesizlik,
                        piyasada satışı yapan tedarik şirketine veya toplayıcıya
                        yazılır. Çekişi üretimden düşmeyin.
                    </p>
                )}
                <div className={css.settings}>
                    <button
                        type="button"
                        aria-pressed={compare}
                        onClick={() => setCompare(!compare)}
                    >
                        {label}
                    </button>
                    {other && (
                        <p role="status">
                            Aynı fiyatlar {compareWith.slice(0, 4)} formülüyle:{" "}
                            {sells(shown!.fields.plant) && (
                                <>
                                    dengesizlik{" "}
                                    <b>{tl(other.settlement.netLoss)}</b>,{" "}
                                </>
                            )}
                            KÜPST{" "}
                            <b>
                                {other.charge ? tl(other.charge.amount) : "—"}
                            </b>
                        </p>
                    )}
                </div>
                {(provisional || (other && !provisional)) && (
                    <p className={css.notice}>
                        2027 için yayımlanan formülde taban, ucuz saat borcu ve
                        tavan artışı yok.{" "}
                        <a href="#ne-degisiyor">
                            Uç fiyatlarda uygulama kesinleşmedi.
                        </a>
                    </p>
                )}
                <details className={css.more}>
                    <summary>Diğer ayarlar</summary>
                    <div className={css.fields}>
                        <Labelled label="Tarih" problem={problems.day}>
                            {(control) => (
                                <input
                                    {...control}
                                    type="date"
                                    value={fields.day}
                                    onChange={(e) =>
                                        update({ day: e.target.value })
                                    }
                                />
                            )}
                        </Labelled>
                        <label>
                            Saat
                            <select
                                value={fields.hour}
                                onChange={(e) =>
                                    update({ hour: Number(e.target.value) })
                                }
                            >
                                {deliveryHours.map((h) => (
                                    <option key={h} value={h}>
                                        {hourSpan(h)}
                                    </option>
                                ))}
                            </select>
                        </label>
                        {seller && (
                            <NumberField
                                label="KGÜP (MWh)"
                                value={
                                    fields.linked ? fields.soldMwh : fields.plan
                                }
                                problem={problems.plan}
                                onChange={(plan) => update({ plan, linked: 0 })}
                            />
                        )}
                        <label>
                            KÜPST için santral türü
                            <select
                                value={fields.plant}
                                onChange={(e) => {
                                    const kind = e.target.value as PlantKind;
                                    update({
                                        plant: kind,
                                        faults: 0,
                                        ...(sells(kind)
                                            ? {}
                                            : {
                                                  linked: 1,
                                                  group: 0,
                                                  plan: fields.soldMwh,
                                              }),
                                    });
                                }}
                            >
                                {plantKinds.map((kind) => (
                                    <option key={kind} value={kind}>
                                        {plants.kinds[kind].name}
                                    </option>
                                ))}
                            </select>
                        </label>
                    </div>
                    <div className={css.settings}>
                        {seller && (
                            <>
                                <label>
                                    <input
                                        type="checkbox"
                                        checked={!!fields.linked}
                                        onChange={(e) =>
                                            update({
                                                linked: Number(
                                                    e.target.checked,
                                                ),
                                                plan: fields.soldMwh,
                                            })
                                        }
                                    />{" "}
                                    KGÜP satışla aynı
                                </label>
                                <label>
                                    <input
                                        type="checkbox"
                                        checked={!!fields.group}
                                        onChange={(e) =>
                                            update({
                                                group: Number(e.target.checked),
                                            })
                                        }
                                    />{" "}
                                    {tr.groupToggle}
                                </label>
                            </>
                        )}
                        {fields.plant === "licensed" && faultRule && (
                            <label>
                                <input
                                    type="checkbox"
                                    checked={!!fields.faults}
                                    onChange={(e) =>
                                        update({
                                            faults: Number(e.target.checked),
                                        })
                                    }
                                />{" "}
                                Bu ay birimde en az {faultRule.value} arıza
                                kaydı
                            </label>
                        )}
                    </div>
                </details>
                {shown && details && (
                    <div inert={stale}>
                        <details className={css.steps}>
                            <summary>Hesap adımları</summary>
                            <div className={css.tables}>
                                {sells(shown.fields.plant) && (
                                    <div>
                                        <h3>Dengesizlik</h3>
                                        <StepRows
                                            label="Dengesizlik hesabı"
                                            rows={details.rows}
                                        />
                                    </div>
                                )}
                                <div>
                                    <h3>KÜPST</h3>
                                    {shown.result.charge ? (
                                        <StepRows
                                            label="KÜPST hesabı"
                                            rows={details.planRows}
                                        />
                                    ) : (
                                        <p>
                                            Bu hesaplayıcı 1 Kasım 2026 ve
                                            sonrasındaki KÜPST kurallarını
                                            kapsar.
                                        </p>
                                    )}
                                </div>
                            </div>
                            {sells(shown.fields.plant) && (
                                <p>
                                    Satış fiyatı PTF kabul edildi.{" "}
                                    {shown.fields.group === 1 &&
                                        "Grup içindeki payınız sözleşmenize bağlıdır."}
                                </p>
                            )}
                        </details>
                        <CaseActions
                            title="Enerji dengesizliği ve KÜPST"
                            fields={{
                                ...shown.fields,
                                direction: shown.result.hour.direction,
                            }}
                            summary={
                                plants.kinds[shown.fields.plant].name +
                                "\n" +
                                details.summary +
                                (provisional
                                    ? "\n2027 yayımlanan metin, uç fiyatlarda uygulama kesinleşmedi."
                                    : "")
                            }
                        />
                    </div>
                )}
            </form>
            {shown && sells(shown.fields.plant) && (
                <>
                    <Matrix
                        rules={rules}
                        result={shown.result}
                        day={shown.fields.day}
                        jump={jump}
                    />
                    {gates && shown.result.hour.producedMwh >= 0 && (
                        <Correction
                            hour={shown.fields.hour}
                            gates={gates}
                            result={shown.result}
                        />
                    )}
                </>
            )}
            <History
                rules={rules}
                load={(date, hour) => jump(prices(date, hour))}
            />
        </div>
    );
}

function ResultView({
    result,
    seller,
    name,
    move,
}: {
    result: Result;
    seller: boolean;
    name: string;
    move: (n: number) => void;
}) {
    const { settlement: s, charge } = result;
    return (
        <>
            <div className={css.top}>
                {seller ? (
                    <>
                        <p>
                            {energy(s.soldMwh)} sattınız,{" "}
                            {energy(s.producedMwh)} ürettiniz.{" "}
                            {s.kind === "balanced"
                                ? "Satışla üretim eşit."
                                : energy(s.absImbalanceMwh) +
                                  (s.kind === "negative"
                                      ? " eksik."
                                      : " fazla.")}
                        </p>
                        <div>
                            {name}
                            <output aria-label={name}>{tl(s.netLoss)}</output>
                        </div>
                    </>
                ) : (
                    <p>
                        Planınız {energy(result.hour.planMwh)}, üretiminiz{" "}
                        {energy(s.producedMwh)}.
                    </p>
                )}
                <div>
                    KÜPST
                    <output aria-label="KÜPST">
                        {charge ? tl(charge.amount) : "—"}
                    </output>
                </div>
            </div>
            {seller && (
                <p>
                    Dengeleme talimatı ve frekans hizmeti olmayan saatler
                    içindir.
                    {result.hour.inGroup &&
                        " Grup hesabı, şebekeden çekişi olmayan santral içindir."}
                </p>
            )}
            <Mountain result={result} seller={seller} move={move} />
        </>
    );
}
function Matrix({
    day,
    rules,
    result,
    jump,
}: Props & { result: Result; jump: (fields: Partial<Fields>) => void }) {
    return (
        <section className={css.matrix}>
            <h3>Sistem yönü maliyeti nasıl değiştirir?</h3>
            <div>
                <span>Üretim</span>
                {systemDirections.map((direction) => (
                    <b key={direction}>{tr.directions[direction]}</b>
                ))}
                {[-1, 1].map((delta) => {
                    const producedMwh = formatInputNumber(
                        Number((result.hour.soldMwh + delta).toFixed(9)),
                    );
                    const label = delta < 0 ? "1 MWh eksik" : "1 MWh fazla";
                    return (
                        <div key={delta}>
                            <span>{label}</span>
                            {systemDirections.map((direction) => {
                                const factors = imbalanceRules(
                                    rules,
                                    direction,
                                    day,
                                )!;
                                const rate =
                                    delta < 0
                                        ? "+" + percent(factors.k.value)
                                        : "−" + percent(factors.l.value);
                                const { dayAheadPrice, systemMarginalPrice } =
                                    result.hour;
                                const marginal = onSide(
                                    direction,
                                    formatInputNumber(dayAheadPrice),
                                    formatInputNumber(systemMarginalPrice),
                                );
                                const cost = perUnit(
                                    {
                                        ...result.hour,
                                        direction,
                                        systemMarginalPrice:
                                            marginal ===
                                            formatInputNumber(
                                                systemMarginalPrice,
                                            )
                                                ? systemMarginalPrice
                                                : dayAheadPrice,
                                    },
                                    factors,
                                );
                                return (
                                    <button
                                        key={direction}
                                        type="button"
                                        aria-pressed={
                                            direction ===
                                                result.hour.direction &&
                                            result.settlement.imbalanceMwh ===
                                                delta
                                        }
                                        onClick={() =>
                                            jump({
                                                direction,
                                                producedMwh,
                                                systemMarginalPrice: marginal,
                                            })
                                        }
                                    >
                                        <span className="sr-only">
                                            {tr.directions[direction]},{" "}
                                            {label}{" "}
                                        </span>
                                        <b>
                                            {tl(
                                                delta < 0
                                                    ? cost.short
                                                    : cost.long,
                                            )}
                                        </b>
                                        <small>{rate}</small>
                                    </button>
                                );
                            })}
                        </div>
                    );
                })}
            </div>
            <p>
                Bu saatin fiyatlarıyla 1 MWh'in kaybı. Oranlar normal fiyatlı
                saatler içindir.{" "}
                <a href="#nasil-hesaplanir">Taban ve tavan kuralları</a>
            </p>
        </section>
    );
}
