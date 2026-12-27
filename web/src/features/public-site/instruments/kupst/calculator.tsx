"use client";

import { useState, type ReactNode } from "react";
import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import { kupstRules, plantKinds, type PlantKind } from "@/lib/kupst";
import { ruleOn, type MarketRuleBook } from "@/lib/market-rules";
import { Labelled, NumberField } from "@/features/public-site/calculator-parts";
import copy from "@/features/public-site/kupst-calculator.tr.json";
import { formatInputNumber as textOf } from "@/features/public-site/number-input";
import {
    countsConsumption,
    hourName,
    readDay,
    readHour,
    type HourField,
    type HourText,
} from "@/features/public-site/kupst-input";
import { CaseActions, useCaseFragment } from "../case-actions";
import { caseFragment } from "../case-fragment";
import { CaseChips } from "../case-chips";
import { useSwipeSafe } from "../drag-range";
import { hourSpan } from "../gates";
import type { MarketHour } from "../market-days";
import {
    example,
    fields,
    fromLink,
    initialCloud,
    linkFields,
    result,
    scenarios,
    withoutFloor,
    type Cloud,
    type Settings,
    type Selection,
} from "./model";
import { Scene } from "./scene";
import { Sheet } from "./sheet";
import { Steps } from "./steps";
import styles from "./page.module.css";

type Props = {
    today: string;
    start: string;
    end: string;
    book: MarketRuleBook;
    prices: MarketHour[];
    comparison: ReactNode;
    children: ReactNode;
};
const cases = [
    { id: "zero", label: "Fiyat 0 TL olsa" },
    { id: "plus", label: "Fazla (+2 MWh)" },
] as const;
const inputs: HourField[] = [
    "planMwh",
    "producedMwh",
    "dayAheadPrice",
    "systemMarginalPrice",
];

export default function Calculator(props: Props) {
    const params = useCaseFragment();

    const [shared, setShared] = useState(params);
    if (params && params !== shared) setShared(params);
    return (
        <div className={styles.page}>
            <Workspace
                {...props}
                key={shared?.toString()}
                shared={fromLink(shared, props.book)}
            />
            <div className={styles.tail}>{props.children}</div>
        </div>
    );
}

function Workspace({
    today,
    start,
    end,
    book,
    prices,
    comparison,
    shared,
}: Props & { shared: Selection | null }) {
    const [settings, setSettings] = useState<Settings>(
        shared ?? { day: today, kind: "licensed", faults: false },
    );
    const { day, kind, faults } = settings;
    const [cloud, setCloud] = useState(initialCloud);
    const [requested, setSelected] = useState(shared?.hour ?? 13);
    const [edits, setEdits] = useState<Record<number, HourText>>(
        shared ? { [shared.hour]: shared.text } : {},
    );
    const readings = new Map(
        Object.entries(edits).map(
            ([hour, fields]) => [Number(hour), readHour(fields, kind)] as const,
        ),
    );
    const invalid = [...readings].find(([, value]) => "problems" in value);
    const selected = invalid?.[0] ?? requested;
    const edit = edits[selected];
    const adjusted = readings.size > 0;
    const [preset, setPreset] = useState("");
    const [{ sheet, index }, setDayInput] = useState({ sheet: "", index: 0 });
    const rules = kupstRules(book, kind, faults, day);
    const pasted = sheet ? readDay(sheet, kind) : null;
    const error =
        pasted && "problem" in pasted
            ? (pasted.row ? `${pasted.row}. satır: ` : "") +
              copy.problems[pasted.problem]
            : undefined;
    const hours = example(prices, cloud);
    const first = prices[0]!.hour;
    const sample = hours[selected - first];
    const text = edit ?? fields(sample!);
    const read = readings.get(selected) ?? { hour: sample! };
    const own = pasted && "hours" in pasted ? pasted.hours : undefined;
    const partial = own && own.length !== 24;
    const picked = sheet ? index : sample ? selected - first : 0;
    const changed = sample
        ? hours.map((hour, i) => readings.get(i + first) ?? { hour })
        : [read];
    const rows = sheet
        ? own
        : changed
              .map((row) => ("hour" in row ? row.hour : undefined))
              .filter((row) => row !== undefined);
    const current =
        rows && rules && (sheet || rows.length === changed.length)
            ? { bill: result(rows, rules), rules, picked }
            : null;
    // The last valid drawing stays on screen, dimmed, while a value is typed.
    const [kept, setKept] = useState(current);
    const shown = current ?? kept;
    const bill = shown?.bill;
    const charge = shown?.bill.charges[shown.picked];
    const stale = !current && !!shown;
    const keep = () => {
        if (current) setKept(current);
    };
    const depth = useSwipeSafe((value) => choose({ ...cloud, depth: value }));
    const hourChoices = sample
        ? prices.map((price) => price.hour)
        : [...prices.map((price) => price.hour), selected].sort(
              (a, b) => a - b,
          );
    const name = copy.kinds[kind].name;
    const label =
        sheet && own ? hourName(index, own.length) : hourSpan(selected);
    const measuring = countsConsumption(kind);

    const market = sheet || edit ? undefined : prices[selected - first];
    const imbalance =
        charge && !partial && !kind.startsWith("unlicensed")
            ? caseFragment({
                  day,
                  hour: sheet ? index : selected,
                  plant: kind,
                  faults: Number(faults),
                  direction: market?.direction ?? "balanced",
                  group: 0,
                  linked: 1,
                  plan: textOf(charge.planMwh),
                  soldMwh: textOf(charge.planMwh),
                  producedMwh: textOf(charge.producedMwh),
                  dayAheadPrice: textOf(charge.dayAheadPrice),
                  systemMarginalPrice: textOf(charge.systemMarginalPrice),
              })
            : null;

    function choose(next: Cloud) {
        keep();
        setCloud(next);
        setSelected(Math.round(next.centre));
        setEdits({});
        setPreset("");
        setDayInput({ sheet: "", index: 0 });
    }
    function modify(values: HourText) {
        keep();
        setSelected(selected);
        setEdits({ ...edits, [selected]: values });
        setPreset("");
    }
    function select(hour: number) {
        if (sheet) setDayInput({ sheet, index: hour });
        else {
            if (!hours[hour - first] && !edits[hour])
                setEdits({ ...edits, [hour]: text });
            setPreset("");
            setSelected(hour);
        }
    }
    function upload(value: string) {
        keep();
        const parsed = readDay(value, kind);
        setDayInput({
            sheet: value,
            index:
                "hours" in parsed && rules
                    ? Math.max(
                          0,
                          result(parsed.hours, rules).charges.findIndex(
                              (c) => c.amount > 0,
                          ),
                      )
                    : 0,
        });
    }

    return (
        <form aria-label={copy.form} onSubmit={(e) => e.preventDefault()}>
            <div className={styles.workspace}>
                <div className={styles.example}>
                    <div className={styles.toolbar}>
                        <strong>
                            {sheet
                                ? "Yapıştırılan veriler"
                                : adjusted
                                  ? "Kendi değerleriniz"
                                  : "← Bulutu sürükleyin →"}
                        </strong>
                        <a href="#gunluk-hesap">24 saat yapıştır ↓</a>
                    </div>
                    {!bill && (
                        <div className={styles.placeholder}>
                            Hesaplamak için işaretli alanı düzeltin.
                        </div>
                    )}
                    {bill && (
                        <Scene
                            stale={stale}
                            rows={bill.charges}
                            unit={partial ? "Satır" : "Saat"}
                            first={
                                sheet
                                    ? partial
                                        ? 1
                                        : 0
                                    : sample
                                      ? first
                                      : selected
                            }
                            cloud={sheet || adjusted ? undefined : cloud}
                            selected={picked}
                            select={(i) =>
                                select(
                                    sheet ? i : sample ? i + first : selected,
                                )
                            }
                            move={(centre) => choose({ ...cloud, centre })}
                        />
                    )}
                    {!sheet && (
                        <div className={styles.controls}>
                            <span aria-hidden="true">Bulut</span>
                            <CaseChips
                                label="Bulut"
                                cases={scenarios}
                                selected={adjusted ? "custom" : cloud.mode}
                                onSelect={(mode) =>
                                    mode !== "custom" &&
                                    choose(
                                        mode === "late"
                                            ? { mode, centre: 14, depth: 50 }
                                            : { ...initialCloud, mode },
                                    )
                                }
                            />
                            {!adjusted && (
                                <label className={styles.depth}>
                                    Bulutun kestiği üretim{" "}
                                    <input
                                        type="range"
                                        min="0"
                                        max="100"
                                        value={cloud.depth}
                                        {...depth}
                                    />
                                    <strong>
                                        {percent(cloud.depth / 100)}
                                    </strong>
                                </label>
                            )}
                            {adjusted && (
                                <button
                                    type="button"
                                    onClick={() => choose(initialCloud)}
                                >
                                    Örnek güne dön
                                </button>
                            )}
                        </div>
                    )}
                    {bill && (
                        <div className={styles.total} data-stale={stale}>
                            <span>
                                {sheet
                                    ? partial
                                        ? "Ara toplam"
                                        : "Günlük toplam"
                                    : adjusted
                                      ? sample
                                          ? "Düzenlenen örneğin gün toplamı"
                                          : "Seçilen saat"
                                      : "Günün KÜPST toplamı · örnek santral, 15 Kasım 2026 fiyatları"}
                            </span>
                            <strong>{money(bill.total)}</strong>
                        </div>
                    )}
                </div>
                <div className={styles.panel}>
                    <div className={styles.top}>
                        <label className={styles.interactive}>
                            {partial ? "Satır" : "Saat"}
                            <select
                                value={sheet ? index : selected}
                                disabled={!bill}
                                onChange={(e) => select(Number(e.target.value))}
                            >
                                {own
                                    ? own.map((_, i) => (
                                          <option value={i} key={i}>
                                              {hourName(i, own.length)}
                                          </option>
                                      ))
                                    : hourChoices.map((h) => (
                                          <option key={h} value={h}>
                                              {hourSpan(h)}
                                          </option>
                                      ))}
                            </select>
                        </label>
                        <div className={styles.answer} data-stale={stale}>
                            KÜPST <span className={styles.fixed}>{label}</span>
                            {charge ? (
                                <output aria-label={name + " KÜPST"}>
                                    {money(charge.amount)}
                                </output>
                            ) : (
                                <strong>—</strong>
                            )}
                        </div>
                    </div>
                    {charge &&
                        withoutFloor(charge, shown.rules) !== charge.amount && (
                            <div className={styles.floor} data-stale={stale}>
                                Taban fiyat olmasaydı{" "}
                                <strong>
                                    {money(withoutFloor(charge, shown.rules))}
                                </strong>
                            </div>
                        )}
                    {!sheet && (
                        <div className={styles.fields}>
                            {inputs.map((field) => {
                                const issue =
                                    "problems" in read && read.problems[field];
                                return (
                                    <NumberField
                                        key={field}
                                        label={
                                            copy.fields[
                                                field === "producedMwh" &&
                                                measuring
                                                    ? "netMwh"
                                                    : field
                                            ]
                                        }
                                        value={text[field]}
                                        problem={
                                            issue
                                                ? copy.problems[issue]
                                                : undefined
                                        }
                                        onChange={(value) =>
                                            modify({ ...text, [field]: value })
                                        }
                                    />
                                );
                            })}
                        </div>
                    )}
                    {!sheet && (
                        <CaseChips
                            cases={cases}
                            selected={preset}
                            label="Örnek saat"
                            onSelect={(id) => {
                                keep();
                                setCloud(initialCloud);
                                setSelected(13);
                                const row = example(prices, initialCloud)[
                                    13 - first
                                ]!;
                                setPreset(id);
                                setEdits({
                                    13: fields(
                                        id === "zero"
                                            ? {
                                                  ...row,
                                                  dayAheadPrice: 0,
                                                  systemMarginalPrice: 0,
                                              }
                                            : {
                                                  ...row,
                                                  producedMwh: row.planMwh + 2,
                                              },
                                    ),
                                });
                            }}
                        />
                    )}
                    <PlantSettings
                        settings={settings}
                        setSettings={(next) => {
                            keep();
                            setSettings(next);
                        }}
                        book={book}
                        start={start}
                        end={end}
                        valid={!!rules}
                    />
                    {imbalance && (
                        <p className={styles.compare}>
                            {kind === "licensed" && <>{comparison} </>}
                            <a
                                href={
                                    "/tr/rehber/enerji-dengesizligi/" +
                                    imbalance
                                }
                            >
                                Satış plana eşitse dengesizliği hesaplayın →
                            </a>
                            {!market &&
                                charge?.dayAheadPrice ===
                                    charge?.systemMarginalPrice && (
                                    <small>Sistem dengede varsayılır.</small>
                                )}
                        </p>
                    )}
                </div>
            </div>
            {charge && (
                <div
                    className={styles.explain}
                    data-stale={stale}
                    inert={stale}
                >
                    <div>
                        <h3>{label} için hesap adımları</h3>
                        <Steps c={charge} rules={shown.rules} />
                        {!partial && (
                            <CaseActions
                                fields={linkFields(
                                    settings,
                                    sheet ? index : selected,
                                    charge,
                                )}
                                title="KÜPST"
                                summary={`${name} · ${formatDay("tr", day)} · ${label}\nPlan ${energy(charge.planMwh)}, üretim ${energy(charge.producedMwh)}\nPTF ${energyPrice(charge.dayAheadPrice)}, SMF ${energyPrice(charge.systemMarginalPrice)}\nTolerans ${percent(shown.rules.tolerance.value)}, aşım ${energy(charge.beyondToleranceMwh)}\n${energyPrice(charge.price)} × ${energy(charge.beyondToleranceMwh)} × ${percent(shown.rules.coefficient.value)} = ${money(charge.amount)}`}
                            />
                        )}
                    </div>
                </div>
            )}
            <div className={styles.paste} id="gunluk-hesap">
                <div>
                    <h3>Gününüzü hesaplayın</h3>
                    <p>
                        Excel’den dört sütun yapıştırın. Plan ve{" "}
                        {measuring ? "net " : ""}üretim MWh, PTF ve SMF TL/MWh
                        olmalı. İlk saat 00:00. Örnek satır: 10 · 8 · 610,11 ·
                        1,28
                    </p>
                    <Labelled label={copy.paste} problem={error}>
                        {(control) => (
                            <textarea
                                {...control}
                                rows={5}
                                value={sheet}
                                onChange={(e) => upload(e.target.value)}
                            />
                        )}
                    </Labelled>
                    {sheet && (
                        <button type="button" onClick={() => upload("")}>
                            Yapıştırılan verileri temizle
                        </button>
                    )}
                </div>
                {current && own && (
                    <Sheet
                        day={day}
                        rows={current.bill.charges}
                        total={current.bill.total}
                        rules={current.rules}
                    />
                )}
            </div>
        </form>
    );
}

function PlantSettings({
    settings,
    setSettings,
    book,
    start,
    end,
    valid,
}: Pick<Props, "book" | "start" | "end"> & {
    settings: Settings;
    setSettings: (settings: Settings) => void;
    valid: boolean;
}) {
    const { day, kind, faults } = settings;
    const threshold = ruleOn(book, "kupst.manyFaults", day);
    return (
        <div className={styles.interactive}>
            <label>
                {copy.kind}
                <select
                    value={kind}
                    onChange={(e) =>
                        setSettings({
                            day,
                            kind: e.target.value as PlantKind,
                            faults: false,
                        })
                    }
                >
                    {plantKinds.map((key) => (
                        <option key={key} value={key}>
                            {copy.kinds[key].name}
                        </option>
                    ))}
                </select>
            </label>
            {kind === "licensed" && threshold && (
                <label className={styles.faults}>
                    <input
                        type="checkbox"
                        checked={faults}
                        onChange={(e) =>
                            setSettings({
                                ...settings,
                                faults: e.target.checked,
                            })
                        }
                    />
                    Bu ay birimde en az {decimal(threshold.value)} arıza kaydı
                    var
                </label>
            )}
            {kind !== "licensed" && <p>{copy.kinds[kind].note}</p>}
            <details>
                <summary>Hangi santral türünü seçmeliyim?</summary>
                {plantKinds.map((key) => (
                    <p key={key}>
                        <strong>{copy.kinds[key].name}. </strong>
                        {copy.kinds[key].note}
                    </p>
                ))}
            </details>
            <div className={styles.date}>
                <Labelled
                    label="Hangi günün kuralları"
                    problem={
                        !valid
                            ? `${formatDay("tr", start)} – ${formatDay("tr", end)} arasında bir gün seçin.`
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
                            onChange={(e) =>
                                setSettings({
                                    ...settings,
                                    day: e.target.value,
                                })
                            }
                        />
                    )}
                </Labelled>
                <div>
                    {formatDay("tr", day)}
                    <button
                        type="button"
                        onClick={() =>
                            setSettings({
                                ...settings,
                                day:
                                    day < "2027-01-01"
                                        ? "2027-01-01"
                                        : "2026-12-31",
                            })
                        }
                    >
                        {day < "2027-01-01"
                            ? "2027'ye bak"
                            : "2026'yla karşılaştır"}
                    </button>
                </div>
            </div>
        </div>
    );
}
