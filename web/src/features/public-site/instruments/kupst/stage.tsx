"use client";

import { useRef, useState } from "react";
import { decimal, money } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import {
    canPriceKupst,
    kupstOfHour,
    plantKinds,
    type PlantKind,
} from "@/lib/kupst";
import { ruleOn, type Citation } from "@/lib/market-rules";
import {
    Labelled,
    NumberField,
    useClientEnabled,
} from "@/features/public-site/calculator-parts";
import copy from "@/features/public-site/kupst-calculator.tr.json";
import {
    countsConsumption,
    readDay,
    type HourField,
} from "@/features/public-site/kupst-input";
import { CaseChips } from "../case-chips";
import { hourSpan } from "../gates";
import { InlineNumber } from "../inline-number";
import kit from "../instrument.module.css";
import { pricesOf } from "../load-prices";
import { ResultStrip } from "../result-strip";
import { Share } from "../share";
import { useCase } from "./case";
import { csv, linkFields, scenarios, type View } from "./model";
import { Scene } from "./scene";
import { lineOf, priceNote, summaryOf } from "./texts";
import shared from "../stage.module.css";
import styles from "./page.module.css";

export type StageProps = {
    start: string;
    end: string;
    source: Pick<Citation["source"], "title" | "url">;
    period: string;
};

export function Stage(props: StageProps) {
    const { view, act, opened } = useCase();
    const yours: { id: View["show"]; label: string }[] = [
        ...(view.own ? [{ id: "own", label: "Sizin saatiniz" } as const] : []),
        ...(view.sheet
            ? [{ id: "sheet", label: "Yapıştırdığınız gün" } as const]
            : []),
    ];
    return (
        <form
            aria-label={copy.form}
            className={shared.stage}
            data-stage=""
            onSubmit={(event) => event.preventDefault()}
        >
            <Ask />
            {Object.values(view.rules).some(
                (rate) => rate.isFinal === false,
            ) && <p role="status">Sapma bedeli kesinleşmedi.</p>}
            <div className={shared.picture}>
                <Scene
                    key={opened}
                    view={view}
                    move={(centre) => act({ type: "cloud", centre })}
                    select={(hour) => act({ type: "hour", hour })}
                />
                <p className={styles.key} aria-hidden="true">
                    <span data-look="made">Üretim</span>
                    <span data-look="plan">Plan</span>
                    <span data-look="free">Tolerans</span>
                    <span data-look="charged">Ücretli fark</span>
                </p>
                <div className={shared.cases}>
                    <span aria-hidden="true">Bulut</span>
                    <CaseChips
                        label="Bulut"
                        cases={scenarios}
                        selected={
                            view.show === "example"
                                ? view.example.cloud.mode
                                : null
                        }
                        onSelect={(mode) => act({ type: "case", mode })}
                    />
                    {yours.length > 0 && (
                        <CaseChips
                            label="Sizin değerleriniz"
                            cases={yours}
                            selected={view.show}
                            onSelect={(show) => act({ type: "show", show })}
                        />
                    )}
                </div>
                <p className={shared.line}>{lineOf(view)}</p>
            </div>
            <div className={styles.more}>
                <Settings {...props} />
                <OwnDay />
                <Share
                    title="KÜPST"
                    fields={linkFields(view)}
                    summary={summaryOf(view)}
                />
            </div>
            <ResultStrip result="tutar" until="oranlar">
                <span>{view.label}</span>
                <strong>{view.priced ? money(view.charge.amount) : "—"}</strong>
            </ResultStrip>
        </form>
    );
}

function useField(field: HourField) {
    const { view, act } = useCase();
    const problem = view.problems[field];
    return {
        value: view.text[field],
        problem: problem && copy.problems[problem],
        onChange: (value: string) => act({ type: "field", field, value }),
    };
}

function Ask() {
    const { view, act } = useCase();
    const { show, hours, picked, label, sheet, whole } = view;
    const settle = () => act({ type: "settle" });
    const day = money(view.total);
    const amount = view.priced ? money(view.charge.amount) : "—";
    return (
        <div className={shared.ask}>
            <p className={shared.sentence}>
                <select
                    aria-label={whole ? "Saat" : "Satır"}
                    className={kit.inlineSelect}
                    value={picked}
                    onChange={(event) =>
                        act({ type: "hour", hour: Number(event.target.value) })
                    }
                >
                    {hours.map((id) => (
                        <option key={id} value={id}>
                            {whole ? hourSpan(id) : `${id + 1}. satır`}
                        </option>
                    ))}
                </select>{" "}
                arasında{" "}
                <InlineNumber
                    label="Plan (MWh)"
                    onSettle={settle}
                    {...useField("planMwh")}
                />{" "}
                MWh planladınız,{" "}
                <InlineNumber
                    label={
                        countsConsumption(view.plant.kind)
                            ? "Net üretim (MWh)"
                            : "Üretim (MWh)"
                    }
                    onSettle={settle}
                    {...useField("producedMwh")}
                />{" "}
                MWh ürettiniz.
            </p>
            <div className={shared.result} data-stale={view.stale} id="tutar">
                <span>
                    KÜPST{" "}
                    <small>
                        {show === "sheet"
                            ? whole
                                ? "gününüzün toplamı"
                                : `${sheet!.hours.length} satırın toplamı`
                            : label}
                    </small>
                </span>
                <output>
                    {show === "sheet" && view.priced ? day : amount}
                </output>
                <p>
                    {show === "example" && <>Günün toplamı {day} · </>}
                    {show === "sheet" && !view.netDraw ? (
                        <>
                            {label}: {amount}
                        </>
                    ) : (
                        priceNote(view)
                    )}
                </p>
            </div>
        </div>
    );
}

function Settings({ start, end, source, period }: StageProps) {
    const { book, view, act } = useCase();
    const { kind, faults } = view.plant;
    const threshold = ruleOn(book, "kupst.manyFaults", view.day);
    const [typed, setTyped] = useState<string>();
    const wanted = useRef("");
    async function choose(day: string) {
        wanted.current = day;
        setTyped(day);
        if (day < start || day > end || !canPriceKupst(book, day)) return;
        const prices = await pricesOf(day);
        if (wanted.current !== day) return;
        act({ type: "day", day, prices });
        setTyped(undefined);
    }
    const day = typed ?? view.day;
    const outside = day < start || day > end;
    return (
        <details className={`${kit.fold} ${kit.controls}`}>
            <summary>Fiyatı, santrali ve tarihi değiştir</summary>
            <fieldset
                className={shared.settings}
                disabled={!useClientEnabled()}
            >
                <Labelled
                    label="Tarih"
                    hint={formatDay("tr", view.day)}
                    problem={
                        outside
                            ? `${day > end ? "Bu dönemin hesabı henüz yok. " : ""}${formatDay("tr", start)} – ${formatDay("tr", end)} arasında bir gün seçin.`
                            : !canPriceKupst(book, day)
                              ? "Bu dönemin oranı henüz açıklanmadı."
                              : undefined
                    }
                >
                    {(control) => (
                        <input
                            {...control}
                            type="date"
                            value={day}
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
                    <NumberField
                        label={copy.fields.dayAheadPrice}
                        {...useField("dayAheadPrice")}
                    />
                    <NumberField
                        label={copy.fields.systemMarginalPrice}
                        {...useField("systemMarginalPrice")}
                    />
                </div>
                <p>
                    {view.priced || view.netDraw ? (
                        <>{period} fiyatları tarihle gelir. </>
                    ) : (
                        <strong>
                            Bu günün fiyatı burada yok. PTF ve SMF&apos;yi
                            girin.{" "}
                        </strong>
                    )}
                    <a href={source.url}>{source.title}</a>
                </p>
                <Labelled label={copy.kind}>
                    {(control) => (
                        <select
                            {...control}
                            value={kind}
                            onChange={(event) =>
                                act({
                                    type: "plant",
                                    plant: {
                                        kind: event.target.value as PlantKind,
                                        faults: false,
                                    },
                                })
                            }
                        >
                            {plantKinds.map((key) => (
                                <option key={key} value={key}>
                                    {copy.kinds[key].name}
                                </option>
                            ))}
                        </select>
                    )}
                </Labelled>
                {kind === "licensed" && threshold && (
                    <label className={shared.check}>
                        <input
                            type="checkbox"
                            checked={faults}
                            onChange={(event) =>
                                act({
                                    type: "plant",
                                    plant: {
                                        kind,
                                        faults: event.target.checked,
                                    },
                                })
                            }
                        />
                        Bu ay birimde en az {decimal(threshold.value)} arıza
                        kaydı var
                    </label>
                )}
                <p>{copy.kinds[kind].note}</p>
            </fieldset>
        </details>
    );
}

function OwnDay() {
    const { view, act } = useCase();
    const { kind } = view.plant;
    const [text, setText] = useState("");
    const read = text ? readDay(text, kind) : null;
    const problem =
        read && "problem" in read
            ? (read.row ? `${read.row}. satır: ` : "") +
              copy.problems[read.problem]
            : undefined;
    const charges =
        view.show === "sheet"
            ? view.charges.flatMap((charge, id) =>
                  charge.amount ? [{ id, charge }] : [],
              )
            : [];
    function paste(value: string) {
        setText(value);
        const day = readDay(value, kind);
        if ("problem" in day) return;
        const costs = day.hours.map(
            (hour) => kupstOfHour(hour, view.rules).amount,
        );
        act({
            type: "paste",
            hours: day.hours,
            index: costs.indexOf(Math.max(...costs)),
        });
    }
    return (
        <details className={`${kit.fold} ${kit.controls}`}>
            <summary>24 saatinizi yapıştırın</summary>
            <fieldset
                className={shared.settings}
                disabled={!useClientEnabled()}
            >
                <Labelled
                    label="Plan, üretim, PTF ve SMF sütunları"
                    problem={problem}
                    hint="Excel'den kopyalayın. İlk satır 00:00, örnek: 10 · 8 · 610,11 · 1,28"
                >
                    {(control) => (
                        <textarea
                            {...control}
                            rows={4}
                            value={text}
                            onChange={(event) => paste(event.target.value)}
                        />
                    )}
                </Labelled>
                {view.show === "sheet" && (
                    <>
                        <ul className={styles.charges}>
                            {charges.map(({ id, charge }) => (
                                <li key={id}>
                                    <button
                                        type="button"
                                        onClick={() =>
                                            act({ type: "hour", hour: id })
                                        }
                                    >
                                        {view.whole
                                            ? hourSpan(id)
                                            : `${id + 1}. satır`}
                                        <span>
                                            {decimal(charge.deviationMwh)} MWh{" "}
                                            {charge.planMwh > charge.producedMwh
                                                ? "eksik"
                                                : "fazla"}
                                        </span>
                                        <strong>{money(charge.amount)}</strong>
                                    </button>
                                </li>
                            ))}
                        </ul>
                        <a
                            download={`kupst-${view.day}.csv`}
                            href={
                                "data:text/csv;charset=utf-8," +
                                encodeURIComponent(csv(view.charges))
                            }
                        >
                            CSV indir
                        </a>
                    </>
                )}
            </fieldset>
        </details>
    );
}
