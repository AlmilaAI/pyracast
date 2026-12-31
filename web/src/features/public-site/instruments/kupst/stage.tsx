"use client";
import { readNumber } from "@/features/public-site/number-input";
import { PriceSources } from "@/features/public-site/price-sources";
import { priceMessage } from "@/lib/content/price-message";

import { deviationPath } from "@/lib/deviation-metadata";
import { useEffect, useEffectEvent, useState } from "react";
import { decimal, money, percent } from "@/lib/content/figures";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { formatDay } from "@/lib/format/time";
import {
    canPriceKupst,
    kupstRules,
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
    type HourField,
} from "@/features/public-site/kupst-input";
import { Assumptions } from "../assumptions";
import { CaseChips } from "../case-chips";
import { caseFragment } from "../case-fragment";
import { dayProblem, type DayRange } from "../day-range";
import { hourSpan } from "../gates";
import { InlineNumber } from "../inline-number";
import kit from "../instrument.module.css";
import { pricesOf } from "../load-prices";
import { ResultStrip } from "../result-strip";
import { Share } from "../share";
import { WhoPays } from "../who-pays";
import { useCase } from "./case";
import {
    selectedRow,
    samplePaste,
    imbalanceFields,
    linkFields,
    scenarios,
    type View,
} from "./model";
import type { SystemDirection } from "@/lib/imbalance";
import { Scene } from "./scene";
import { lineOf, summaryOf } from "./texts";
import shared from "../stage.module.css";
import styles from "./page.module.css";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);

export type StageProps = {
    days: Record<string, DayRange>;
    directions: Record<SystemDirection, string>;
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
            <Ask {...props} />
            <div className={shared.picture}>
                <Scene
                    key={opened}
                    view={view}
                    move={(centre) => act({ type: "cloud", centre })}
                    select={(hour) => act({ type: "hour", hour })}
                />
                <p className={styles.key} aria-hidden="true">
                    <span data-look="made">Gerçekleşen üretim</span>
                    <span data-look="plan">Üretim planı</span>
                    <span data-look="free">Ücretsiz pay (tolerans)</span>
                    <span data-look="charged">Ücretli fark</span>
                    <span data-look="bill">KÜPST bedeli</span>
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
            <div>
                <OwnDay key={opened} />
                {view.priced && !view.stale && (
                    <Share
                        title="KÜPST"
                        fields={linkFields(view)}
                        summary={summaryOf(view)}
                    />
                )}
                <a className={shared.next} href={deviationPath.tr}>
                    Günlük ve aylık sapma maliyetini hesapla →
                </a>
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
        problem:
            problem === "priceOutOfRange"
                ? priceMessage(field, view.rules.limits)
                : problem && copy.problems[problem],
        onChange: (value: string) => act({ type: "field", field, value }),
    };
}

function needsPrices(view: View) {
    if (view.show === "own")
        return (
            view.problems.dayAheadPrice === "missing" ||
            view.problems.systemMarginalPrice === "missing"
        );
    return !view.priced && !view.badField;
}

function Ask(props: StageProps) {
    const { view, act } = useCase();
    const { show, hours, picked, label, sheet, whole } = view;
    const settle = () => act({ type: "settle" });
    const day = money(view.total);
    const amount = view.priced ? money(view.charge.amount) : "—";
    const status =
        view.requestedDay !== undefined
            ? view.loading
                ? "Fiyatlar yükleniyor…"
                : "Bu tarihte bu santral için oran yok."
            : view.badField
              ? `${view.badRow + 1}. satır: ${priceMessage(view.badField, view.rules.limits)}`
              : view.pending
                ? view.canUsePrice
                    ? "Eksik saatleri tamamlayın veya tek fiyatı seçin."
                    : "Her satıra PTF ve SMF ekleyin."
                : view.netDraw
                  ? copy.problems.negativeProduction
                  : needsPrices(view)
                    ? "Fiyat eksik. “Değiştir” bölümünde PTF ve SMF'yi girin."
                    : !view.priced
                      ? "Hatalı değeri düzeltin."
                      : show === "example"
                        ? `Günün toplamı ${day}`
                        : show === "sheet"
                          ? `${label}: ${amount}`
                          : null;
    const abovePlan =
        show === "sheet"
            ? view.charges.some((charge) => charge.producedMwh > charge.planMwh)
            : view.charge.producedMwh > view.charge.planMwh;
    return (
        <div className={shared.ask}>
            <strong>{view.isExample ? "Örnek" : "Sizin hesabınız"}</strong>
            <p className={shared.sentence}>
                <select
                    id="kupst-hour"
                    name="hour"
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
                    name="planMwh"
                    label="Planladığınız üretim (MWh)"
                    onSettle={settle}
                    {...useField("planMwh")}
                />{" "}
                MWh planladınız,{" "}
                <InlineNumber
                    name="producedMwh"
                    label={
                        countsConsumption(view.plant.kind)
                            ? "Gerçekleşen net üretim (MWh)"
                            : "Gerçekleşen üretim (MWh)"
                    }
                    onSettle={settle}
                    {...useField("producedMwh")}
                />{" "}
                MWh ürettiniz.
            </p>
            <div className={shared.result} data-stale={view.stale} id="tutar">
                <span>
                    Plandan sapma bedeli (KÜPST){" "}
                    <small>
                        {show === "sheet"
                            ? whole
                                ? "gününüzün toplamı"
                                : `${sheet!.hours.length}/24 saat`
                            : label}
                    </small>
                </span>
                <output>
                    {show === "sheet" && view.priced ? day : amount}
                </output>
                {status && <p>{status}</p>}
            </div>
            {Object.values({ ...view.rules, ...view.rules.limits }).some(
                (rate) => "isFinal" in rate && rate.isFinal === false,
            ) && (
                <p className={shared.notice} role="status">
                    Sapma bedeli kesinleşmedi.
                </p>
            )}
            {view.canOpenImbalance && !view.direction && (
                <p className={shared.notice}>
                    Dengesizlik hesabı için “Değiştir” bölümünde sistem yönünü
                    seçin.
                </p>
            )}
            <Settings {...props} />
            <WhoPays kind={view.plant.kind} abovePlan={abovePlan} />
            <p className={shared.infoNote}>
                Bilgi amaçlıdır; kesin tutar EPİAŞ&apos;ın uzlaştırma
                bildirimindedir.
            </p>
            {view.canOpenImbalance && view.direction && (
                <a
                    className={shared.next}
                    href={imbalancePath + caseFragment(imbalanceFields(view))}
                >
                    Bu saatin dengesizliğini hesapla →
                </a>
            )}
        </div>
    );
}

function canSelectDirection(view: View) {
    if (!view.typedPrices) return false;
    if (view.canOpenImbalance) return true;
    if (view.show !== "own") return false;
    const ptf = readNumber(view.text.dayAheadPrice);
    const smf = readNumber(view.text.systemMarginalPrice);
    const { priceCeiling, balancingPriceCeiling } = view.rules.limits;
    return (
        "value" in ptf &&
        "value" in smf &&
        ptf.value === smf.value &&
        ptf.value > balancingPriceCeiling.value &&
        ptf.value <= priceCeiling.value
    );
}

function PriceNote({ view, period }: { view: View; period: string }) {
    const { examplePriceDay } = view;
    if (view.requestedDay !== undefined || view.typedPrices) return null;
    if (view.dayPrices?.length && !examplePriceDay)
        return <>{period} fiyatları tarihle gelir. </>;
    return (
        <strong>
            Bu günün fiyatı burada yok
            {examplePriceDay &&
                `, ${formatDay("tr", examplePriceDay)} fiyatları örnektir`}
            . PTF ve SMF&apos;yi girin.{" "}
        </strong>
    );
}

function Settings({ days: ranges, directions, source, period }: StageProps) {
    const { book, view, act } = useCase();
    const { kind, faults } = view.plant;
    const days = ranges[kind]!;
    const threshold = ruleOn(book, "kupst.manyFaults", view.day);
    const highFaultRate = kupstRules(
        book,
        "licensed",
        true,
        view.day,
    )?.coefficient;
    const day = view.requestedDay ?? view.day;
    const problem = dayProblem(day, days, (priced) =>
        canPriceKupst(book, priced, kind, faults),
    );
    const loading = view.loading;
    useEffect(() => {
        if (!loading) return;
        let cancelled = false;
        void pricesOf(day).then((prices) => {
            if (!cancelled) act({ type: "day", day, prices });
        });
        return () => {
            cancelled = true;
        };
    }, [act, day, loading]);
    const hasPrices =
        view.requestedDay === undefined &&
        !view.pending &&
        view.priced &&
        !view.stale;
    const missingPrices =
        view.requestedDay === undefined &&
        !view.pending &&
        !view.netDraw &&
        needsPrices(view);
    return (
        <Assumptions
            day={view.day}
            dayAheadPrice={hasPrices ? view.charge.dayAheadPrice : undefined}
            systemMarginalPrice={
                hasPrices ? view.charge.systemMarginalPrice : undefined
            }
            missingPrices={missingPrices}
            assumedPrices={hasPrices && view.typedPrices}
            examplePriceDay={view.examplePriceDay}
            hourlyPrices={
                hasPrices &&
                view.show === "sheet" &&
                view.sheetPriceSource !== "uniform"
                    ? view.sheetPriceSource === "day"
                        ? "günün saatlik fiyatları"
                        : "saatlik fiyatlarınız"
                    : undefined
            }
            plantName={copy.kinds[kind].name}
            faults={
                kind === "licensed" && faults
                    ? threshold
                        ? `${decimal(threshold.value)}+ arıza`
                        : "sık arıza"
                    : undefined
            }
        >
            <fieldset
                className={shared.settings}
                disabled={!useClientEnabled()}
            >
                <Labelled
                    label="Tarih"
                    hint={formatDay("tr", view.day)}
                    problem={problem}
                >
                    {(control) => (
                        <input
                            {...control}
                            name="day"
                            type="date"
                            value={day}
                            min={days.start}
                            max={days.end}
                            onChange={(event) =>
                                act({
                                    type: "requestedDay",
                                    day: event.target.value,
                                })
                            }
                        />
                    )}
                </Labelled>
                <div
                    className={shared.prices}
                    inert={loading}
                    onBlur={() => act({ type: "settle" })}
                >
                    <NumberField
                        name="dayAheadPrice"
                        label={copy.fields.dayAheadPrice}
                        {...useField("dayAheadPrice")}
                    />
                    <NumberField
                        name="systemMarginalPrice"
                        label={copy.fields.systemMarginalPrice}
                        {...useField("systemMarginalPrice")}
                    />
                </div>
                {canSelectDirection(view) && (
                    <Labelled label="Sistem yönü">
                        {(control) => (
                            <select
                                {...control}
                                name="direction"
                                value={view.direction ?? ""}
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
                                {Object.entries(directions).map(
                                    ([d, label]) => (
                                        <option key={d} value={d}>
                                            {label}
                                        </option>
                                    ),
                                )}
                            </select>
                        )}
                    </Labelled>
                )}
                <p>
                    <PriceNote view={view} period={period} />
                    <a href={source.url}>{source.title}</a>
                </p>
                {view.requestedDay === undefined && (
                    <PriceSources limits={view.rules.limits} />
                )}
                <Labelled label={copy.kind}>
                    {(control) => (
                        <select
                            {...control}
                            name="plantKind"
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
                                <option
                                    key={key}
                                    value={key}
                                    disabled={
                                        !canPriceKupst(book, view.day, key)
                                    }
                                >
                                    {copy.kinds[key].name}
                                </option>
                            ))}
                        </select>
                    )}
                </Labelled>
                {kind === "licensed" && threshold && (
                    <label className={shared.check}>
                        <input
                            id="kupst-faults"
                            name="faults"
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
                        Bu ay bu üretim biriminde en az{" "}
                        {decimal(threshold.value)} arıza kaydı var
                        {highFaultRate
                            ? ` (katsayı ${percent(highFaultRate.value)} olur)`
                            : ""}
                    </label>
                )}
                <p>{copy.kinds[kind].note}</p>
            </fieldset>
        </Assumptions>
    );
}

function OwnDay() {
    const [parser, setParser] = useState<typeof import("./paste") | null>();
    return (
        <details
            className={`${kit.fold} ${kit.controls}`}
            onToggle={(event) => {
                if (event.currentTarget.open && !parser)
                    void import("./paste").then(setParser, () =>
                        setParser(null),
                    );
            }}
        >
            <summary>24 saatinizi yapıştırın</summary>
            {parser === null && <p>Tablo yüklenemedi. Kapatıp yeniden açın.</p>}
            {parser && <DayFields {...parser} />}
        </details>
    );
}

function DayFields({
    csv,
    pasteProblems,
    readPasteDay,
}: typeof import("./paste")) {
    const { view, act } = useCase();
    const { kind } = view.plant;
    const [{ text, uniform }, setPasted] = useState({
        text: "",
        uniform: false,
    });
    const { dayAheadPrice, systemMarginalPrice } = view.charge;
    const charges =
        view.show === "sheet"
            ? view.charges.flatMap((charge, id) =>
                  charge.amount ? [{ id, charge }] : [],
              )
            : [];
    const read = (value: string, onePrice: boolean) =>
        readPasteDay(value, kind, {
            day: view.dayPrices,
            limits: view.rules.limits,
            uniform: onePrice ? { dayAheadPrice, systemMarginalPrice } : null,
        });
    function problemOf(day: ReturnType<typeof read>) {
        if ("partial" in day)
            return `${day.partial}/24 saat. Eksik satırları tamamlayın veya her satıra PTF ve SMF ekleyin.`;
        if (!("problem" in day)) return undefined;
        const message =
            day.problem === "priceOutOfRange"
                ? priceMessage(day.field!, view.rules.limits)
                : day.problem in pasteProblems
                  ? pasteProblems[day.problem as keyof typeof pasteProblems]
                  : copy.problems[day.problem as keyof typeof copy.problems];
        return (day.row ? `${day.row}. satır: ` : "") + message;
    }
    // Read on every render, so the text always answers to the day and plant in view.
    const problem = text
        ? problemOf(read(text, uniform && !view.pending))
        : undefined;
    function send(value: string, mode?: "uniform" | "sample") {
        const day = value ? read(value, mode === "uniform") : null;
        if (!day || !("hours" in day)) {
            act({ type: "pending", pending: !!day });
            return;
        }
        act({
            type: "paste",
            sample: mode === "sample",
            hours: day.hours,
            index: selectedRow(day.hours, view.rules),
            priceSource: day.priceSource,
        });
    }
    function paste(value: string, mode?: "uniform" | "sample") {
        setPasted({ text: value, uniform: mode === "uniform" });
        send(value, mode);
    }
    // Another day or plant may accept the text that waits.
    const sendWaiting = useEffectEvent(() => {
        if (text && view.pending) send(text);
    });
    useEffect(() => sendWaiting(), [view.day, kind]);
    return (
        <fieldset className={shared.settings} disabled={!useClientEnabled()}>
            <div className={kit.actions}>
                <button
                    type="button"
                    onClick={() => paste(samplePaste(view.dayPrices), "sample")}
                >
                    Örnek 24 saat doldur
                </button>
            </div>
            <Labelled
                label="Plan ve üretim (isteğe bağlı: PTF, SMF)"
                problem={problem}
                hint="Excel'den 2 sütun (Plan, Üretim) veya 4 sütun (Plan, Üretim, PTF, SMF) yapıştırın. 24 satır yapıştırırsanız ilk satır 00:00 saatidir."
            >
                {(control) => (
                    <textarea
                        {...control}
                        name="dayRows"
                        rows={4}
                        value={text}
                        onChange={(event) => paste(event.target.value)}
                    />
                )}
            </Labelled>
            {view.pending && view.canUsePrice && (
                <button type="button" onClick={() => paste(text, "uniform")}>
                    Tek fiyat uygula (PTF {decimal(dayAheadPrice)}, SMF{" "}
                    {decimal(systemMarginalPrice)} TL/MWh)
                </button>
            )}
            {view.sheetPriceSource === "day" && view.priced && (
                <p className={styles.priceSourceNote} role="status">
                    PTF ve SMF, {view.examplePriceDay && "örnek olarak "}
                    {formatDay("tr", view.examplePriceDay ?? view.day)} gününün
                    08:00–17:00 kayıtlarından alındı. Kendi fiyatlarınızı
                    kullanmak için 3. ve 4. sütuna PTF ve SMF ekleyin.
                </p>
            )}
            {view.sheetPriceSource === "uniform" && view.priced && (
                <p className={styles.priceSourceNote} role="status">
                    Tüm satırlarda aynı PTF ve SMF değerleri kullanıldı (PTF{" "}
                    {decimal(dayAheadPrice)}, SMF {decimal(systemMarginalPrice)}{" "}
                    TL/MWh).
                </p>
            )}
            {view.show === "sheet" && view.priced && !problem && (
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
    );
}
