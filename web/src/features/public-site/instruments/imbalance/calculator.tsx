"use client";

import { useState } from "react";
import { decimal, energy, percent } from "@/lib/content/figures";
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
    prices,
    readFields,
    restore,
    tl,
    type Fields,
    type Result,
} from "./model";
import css from "./page.module.css";

type Props = { rules: MarketRuleBook; day: string };

const first = prices("2026-12-10");
const ceiling = prices("2026-12-10", 8);
const cases = [
    { label: "10 Aralık · açık", data: first },
    { label: "13 Aralık · fazla", data: prices("2026-12-13") },
    { label: "20 Aralık · sıfır", data: prices("2026-12-20") },
    {
        label: decimal(Number(ceiling.dayAheadPrice)) + " TL tavan",
        data: ceiling,
    },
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
    const gates = gatesOf(rules, fields.day);
    const update = (patch: Partial<Fields>) => set({ ...fields, ...patch });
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
    const details = result && breakdown(fields, result);
    const plant = plants.kinds[fields.plant];
    return (
        <div className={css.instrument}>
            <form
                aria-label="Kendi saatinizin dengesizlik tutarını hesaplayın"
                onSubmit={(e) => e.preventDefault()}
            >
                {result && details ? (
                    <ResultView
                        result={result}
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
                        {tr.directions[fields.direction]} · {plant.name}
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
                            "plan",
                            "dayAheadPrice",
                            "systemMarginalPrice",
                        ] as const
                    ).map((key) => (
                        <NumberField
                            key={key}
                            label={
                                key === "plan" ? "KGÜP (MWh)" : tr.fields[key]
                            }
                            value={
                                key === "plan" && fields.linked
                                    ? fields.soldMwh
                                    : fields[key]
                            }
                            problem={problems[key]}
                            onChange={(v) =>
                                update(
                                    key === "plan"
                                        ? { plan: v, linked: 0 }
                                        : { [key]: v },
                                )
                            }
                        />
                    ))}
                    <label>
                        Sistem yönü
                        <select
                            value={fields.direction}
                            onChange={(e) =>
                                update({
                                    direction: e.target
                                        .value as SystemDirection,
                                })
                            }
                        >
                            {systemDirections.map((d) => (
                                <option key={d} value={d}>
                                    {tr.directions[d]}
                                </option>
                            ))}
                        </select>
                    </label>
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
                </div>
                <div className={css.settings}>
                    <label>
                        <input
                            type="checkbox"
                            checked={!!fields.linked}
                            onChange={(e) =>
                                update({
                                    linked: Number(e.target.checked),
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
                                update({ group: Number(e.target.checked) })
                            }
                        />{" "}
                        {tr.groupToggle}
                    </label>
                    <span>{formatDay("tr", fields.day, "long")}</span>
                    <button
                        type="button"
                        onClick={() =>
                            update({
                                day: compareWith,
                            })
                        }
                    >
                        {label}
                    </button>
                </div>
                {provisional && result && (
                    <p className={css.notice}>
                        2027 için yayımlanan formülde taban, ucuz saat borcu ve
                        tavan artışı yok.{" "}
                        <a href="#ne-degisiyor">Uç fiyatlarda uygulama açık.</a>
                    </p>
                )}
                <div className={css.settings}>
                    <label>
                        KÜPST için santral türü
                        <select
                            value={fields.plant}
                            onChange={(e) =>
                                update({
                                    plant: e.target.value as PlantKind,
                                    faults: 0,
                                })
                            }
                        >
                            {plantKinds.map((kind) => (
                                <option key={kind} value={kind}>
                                    {plants.kinds[kind].name}
                                </option>
                            ))}
                        </select>
                    </label>
                    {fields.plant === "licensed" && faultRule && (
                        <label>
                            <input
                                type="checkbox"
                                checked={!!fields.faults}
                                onChange={(e) =>
                                    update({ faults: Number(e.target.checked) })
                                }
                            />{" "}
                            Bu ay birimde en az {faultRule.value} arıza kaydı
                        </label>
                    )}
                </div>
                {fields.plant !== "licensed" && <p>{plant.note}</p>}
                {fields.plant.startsWith("unlicensed") && (
                    <p>Dengesizlik piyasada satış yapan taraf içindir.</p>
                )}
                {result && details && (
                    <>
                        <details className={css.steps}>
                            <summary>Hesap adımları</summary>
                            <div className={css.tables}>
                                <div>
                                    <h3>Dengesizlik</h3>
                                    <StepRows
                                        label="Dengesizlik hesabı"
                                        rows={details.rows}
                                    />
                                </div>
                                <div>
                                    <h3>KÜPST</h3>
                                    {result.charge ? (
                                        <StepRows
                                            label="KÜPST hesabı"
                                            rows={details.planRows}
                                        />
                                    ) : (
                                        <p>
                                            Santral türüne göre KÜPST hesabı 1
                                            Kasım 2026'da başlar.
                                        </p>
                                    )}
                                </div>
                            </div>
                            <p>
                                Satış fiyatı PTF kabul edildi.{" "}
                                {fields.group === 1 &&
                                    "Grup içindeki payınız sözleşmenize bağlıdır."}
                            </p>
                        </details>
                        <CaseActions
                            title="Enerji dengesizliği ve KÜPST"
                            fields={fields}
                            summary={
                                plant.name +
                                "\n" +
                                details.summary +
                                (provisional
                                    ? "\n2027 yayımlanan metin, uç fiyatlarda uygulama açık."
                                    : "")
                            }
                        />
                    </>
                )}
            </form>
            {result && (
                <>
                    <Matrix
                        rules={rules}
                        result={result}
                        day={fields.day}
                        jump={jump}
                    />
                    {gates && result.hour.producedMwh >= 0 && (
                        <Correction
                            hour={fields.hour}
                            gates={gates}
                            result={result}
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
    name,
    move,
}: {
    result: Result;
    name: string;
    move: (n: number) => void;
}) {
    const { settlement: s, charge } = result;
    return (
        <>
            <div className={css.top}>
                <p>
                    {energy(s.soldMwh)} sattınız, {energy(s.producedMwh)}{" "}
                    ürettiniz.{" "}
                    {s.kind === "balanced"
                        ? "Satışla üretim eşit."
                        : energy(s.absImbalanceMwh) +
                          (s.kind === "negative" ? " eksik." : " fazla.")}
                </p>
                <div>
                    {name}
                    <output aria-label={name}>{tl(s.netLoss)}</output>
                </div>
                <div>
                    KÜPST
                    <output aria-label="KÜPST">
                        {charge ? tl(charge.amount) : "—"}
                    </output>
                </div>
            </div>
            <Mountain result={result} move={move} />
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
                                            jump({ direction, producedMwh })
                                        }
                                    >
                                        <span className="sr-only">
                                            {tr.directions[direction]},{" "}
                                            {label}{" "}
                                        </span>
                                        {rate}
                                    </button>
                                );
                            })}
                        </div>
                    );
                })}
            </div>
            <p>
                Oranlar normal fiyatlı saatler içindir.{" "}
                <a href="#nasil-hesaplanir">Taban ve tavan kuralları</a>
            </p>
        </section>
    );
}
