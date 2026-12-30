"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { Language } from "@/i18n/language";
import { shiftDay } from "@/lib/format/time";
import { ruleOn } from "@/lib/market-rules";
import {
    daysInMonth,
    fresh,
    freshnessMs,
    type MarketMonth,
} from "@/lib/market-month";
import { saveFile } from "@/lib/save-file";
import kit from "../instrument.module.css";
import shared from "../stage.module.css";
import { expected, fileGrid, parseGrid, textGrid, type Grid } from "./input";
import { labels, problem } from "./copy";
import {
    calculate,
    kurus,
    type Hour,
    type Plant,
    type Result,
    type Summary,
} from "./model";
import styles from "./page.module.css";

type ReadyMonth = MarketMonth & { expiresAt: number };
type MarketState =
    { state: "loading" | "error" } | { state: "ready"; market: ReadyMonth };
function useMarket(month: string) {
    const [state, set] = useState<MarketState>({ state: "loading" });
    const [attempt, retry] = useState(0);
    useEffect(() => {
        const request = new AbortController();
        let timer: number | undefined;
        async function load() {
            try {
                const requested = performance.now();
                const response = await fetch("/market-month/" + month + "/", {
                    cache: "no-store",
                    signal: request.signal,
                });
                if (!response.ok) throw new Error();
                const market: MarketMonth & { servedAt: string } =
                    await response.json();
                const served = Date.parse(market.servedAt);
                const expiresAt =
                    requested +
                    freshnessMs -
                    Math.max(0, served - Date.parse(market.checked));
                if (request.signal.aborted) return;
                if (
                    market.month !== month ||
                    !fresh(market.checked, served) ||
                    expiresAt <= performance.now() ||
                    market.rows.length !== daysInMonth(month) * 24 ||
                    !market.rules
                )
                    throw new Error();
                set({ state: "ready", market: { ...market, expiresAt } });
                timer = window.setTimeout(
                    () => set({ state: "error" }),
                    expiresAt - performance.now(),
                );
            } catch {
                if (!request.signal.aborted) set({ state: "error" });
            }
        }
        void load();
        return () => {
            request.abort();
            window.clearTimeout(timer);
        };
    }, [month, attempt]);
    return {
        state,
        reload: () => {
            set({ state: "loading" });
            retry(attempt + 1);
        },
    };
}

export function Desk({
    language,
    current,
    initial,
}: {
    language: Language;
    current: string;
    initial: string;
}) {
    const tr = language === "tr";
    const [{ month, period }, select] = useState({
        month: initial,
        period: initial,
    });
    const options = [];
    for (
        let m = current;
        m >= "2025-01";
        m = shiftDay(m + "-01", -1).slice(0, 7)
    )
        options.push(m);
    return (
        <div className={shared.stage}>
            <div className={styles.pick}>
                <label>
                    {tr ? "Teslim ayı" : "Delivery month"}
                    <select
                        value={month}
                        onChange={(event) =>
                            select({
                                month: event.target.value,
                                period: event.target.value,
                            })
                        }
                    >
                        {options.map((value) => (
                            <option key={value}>{value}</option>
                        ))}
                    </select>
                </label>
                <label>
                    {tr ? "Dönem" : "Period"}
                    <select
                        value={period}
                        onChange={(event) =>
                            select({ month, period: event.target.value })
                        }
                    >
                        <option value={month}>
                            {tr ? "Tüm ay" : "Whole month"}
                        </option>
                        {Array.from({ length: daysInMonth(month) }, (_, i) => {
                            const day =
                                month + "-" + String(i + 1).padStart(2, "0");
                            return <option key={day}>{day}</option>;
                        })}
                    </select>
                </label>
                <p>
                    {labels(language).time}
                    <br />
                    {tr
                        ? "Dönemi değiştirince girişler silinir."
                        : "Changing period clears inputs."}
                </p>
            </div>
            <Month
                key={month}
                month={month}
                period={period}
                language={language}
            />
        </div>
    );
}

function Month({
    month,
    period,
    language,
}: {
    month: string;
    period: string;
    language: Language;
}) {
    const { state, reload } = useMarket(month);
    const t = labels(language);
    const tr = language === "tr";
    const market = state.state === "ready" ? state.market : null;
    return (
        <>
            <div className={kit.actions} aria-live="polite">
                {market ? (
                    <p>
                        {t.source(market.checked)} ·{" "}
                        {t.settlement(market.settled)}
                    </p>
                ) : state.state === "loading" ? (
                    tr ? (
                        "Fiyatlar yükleniyor…"
                    ) : (
                        "Loading prices…"
                    )
                ) : (
                    <>
                        <p>
                            {tr
                                ? "Güncel fiyatlar alınamadı."
                                : "Current prices unavailable."}
                        </p>
                        <button type="button" onClick={reload}>
                            {tr ? "Yeniden dene" : "Retry"}
                        </button>
                    </>
                )}
            </div>
            <Entry
                key={period}
                period={period}
                market={market}
                language={language}
            />
        </>
    );
}

type EntryState =
    | { kind: "paste"; text: string }
    | { kind: "loading" }
    | { kind: "failed"; error: unknown }
    | { kind: "file"; grid: Grid };
function decode(input: EntryState, period: string) {
    try {
        if (input.kind === "failed") return { error: input.error };
        if (input.kind === "loading" || (input.kind === "paste" && !input.text))
            return {};
        return {
            parsed: parseGrid(
                input.kind === "paste" ? textGrid(input.text) : input.grid,
                period,
            ),
        };
    } catch (error) {
        return { error };
    }
}

function Entry({
    period,
    market,
    language,
}: {
    period: string;
    market: ReadyMonth | null;
    language: Language;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const [input, setInput] = useState<EntryState>({ kind: "paste", text: "" });
    const [confirmed, confirm] = useState(false);
    const [kind, choose] = useState<Plant["kind"]>("licensed");
    const [faults, setFaults] = useState("0");
    const revision = useRef(0);
    const { parsed, error } = useMemo(
        () => decode(input, period),
        [input, period],
    );
    const allowed = kind === "storage" || /^\d{1,6}$/.test(faults);
    const day = period.length === 7 ? period + "-01" : period;
    const threshold = market && ruleOn(market.rules, "kupst.manyFaults", day);
    function change(next: EntryState) {
        revision.current++;
        setInput(next);
        confirm(false);
    }
    async function open(file: File) {
        change({ kind: "loading" });
        const id = revision.current;
        try {
            const grid = await fileGrid(file);
            if (id === revision.current) change({ kind: "file", grid });
        } catch (error) {
            if (id === revision.current) change({ kind: "failed", error });
        }
    }
    const result = useMemo(
        () =>
            market && parsed && allowed && (!parsed.ambiguous || confirmed)
                ? calculate(
                      market,
                      period,
                      kind === "licensed"
                          ? { kind, faults: Number(faults) }
                          : { kind },
                      parsed.values,
                  )
                : null,
        [market, parsed, allowed, confirmed, period, kind, faults],
    );
    return (
        <div className={styles.columns}>
            <div className={styles.stack}>
                <div className={styles.pick}>
                    <label>
                        {tr ? "Santral" : "Plant"}
                        <select
                            value={kind}
                            onChange={(event) =>
                                choose(
                                    event.target.value === "licensed"
                                        ? "licensed"
                                        : "storage",
                                )
                            }
                        >
                            <option value="licensed">{t.licensed}</option>
                            <option value="storage">{t.storage}</option>
                        </select>
                    </label>
                    {kind === "licensed" && (
                        <label>
                            {t.faults}
                            <input
                                inputMode="numeric"
                                value={faults}
                                onChange={(event) =>
                                    setFaults(event.target.value)
                                }
                                aria-invalid={!allowed}
                            />
                        </label>
                    )}
                </div>
                {kind === "licensed" && threshold && (
                    <p>
                        {tr
                            ? `${threshold.value} ve üzeri kayıtta yüksek KÜPST katsayısı uygulanır.`
                            : `The higher KÜPST rate applies from ${threshold.value} entries.`}
                    </p>
                )}
                {!allowed && (
                    <strong>
                        {tr
                            ? "Arıza sayısını tam sayı olarak girin."
                            : "Enter a whole number of faults."}
                    </strong>
                )}
                <div>
                    <label htmlFor="energies">
                        <strong>
                            {t.sold} | {t.plan} | {t.output} (MWh)
                        </strong>
                    </label>
                    <p>
                        {t.output} · {t.outputBasis(period)}
                    </p>
                    <p>
                        {tr
                            ? `00:00’dan başlayarak gece dahil ${expected(period)} satır yapıştırın.`
                            : `Paste ${expected(period)} rows starting at 00:00, including nights.`}
                    </p>
                </div>
                <textarea
                    id="energies"
                    autoComplete="off"
                    spellCheck={false}
                    autoCapitalize="off"
                    rows={6}
                    value={input.kind === "paste" ? input.text : ""}
                    onChange={(event) =>
                        change({ kind: "paste", text: event.target.value })
                    }
                />
                <details>
                    <summary>
                        {tr
                            ? "Eksik saatler ve sütun biçimi"
                            : "Missing hours and column format"}
                    </summary>
                    <p>
                        {tr
                            ? "Boş hücreleri koruyun. Satır atlıyorsanız en başa Saat sütunu ekleyin."
                            : "Keep empty cells. To skip rows, add Hour as the first column."}{" "}
                        {day} 14:00
                    </p>
                    <p>
                        {tr
                            ? "Başlık isteğe bağlıdır. Sütunları sekme, noktalı virgül veya virgülle ayırın. Binlik ayırıcı kullanmayın."
                            : "Header optional. Separate columns with tabs, semicolons or commas. Omit thousands separators."}
                    </p>
                </details>
                <label>
                    {tr ? "Dosya aç" : "Open file"} · CSV, TSV, XLSX
                    <input
                        type="file"
                        accept=".csv,.tsv,.txt,.xlsx"
                        onChange={(event) => {
                            const file = event.target.files?.[0];
                            event.target.value = "";
                            if (file) void open(file);
                        }}
                    />
                </label>
                <p>
                    {tr
                        ? "Girişler yalnızca bu sekmede işlenir, kaydedilmez."
                        : "Inputs stay in this tab and are never saved."}
                </p>
                {input.kind === "loading" && (
                    <p>{tr ? "Okunuyor…" : "Reading…"}</p>
                )}
                {input.kind === "file" && parsed && (
                    <p>
                        {parsed.values.size} {tr ? "satır okundu" : "rows read"}
                    </p>
                )}
                {error !== undefined && (
                    <strong role="alert">{problem(error, language)}</strong>
                )}
                {parsed?.ambiguous && (
                    <label className={shared.check}>
                        <input
                            type="checkbox"
                            checked={confirmed}
                            onChange={(event) => confirm(event.target.checked)}
                        />
                        {tr
                            ? `“${parsed.ambiguous}” ondalık ayırıcıdır`
                            : `“${parsed.ambiguous}” is the decimal separator`}
                    </label>
                )}
            </div>
            {result && market ? (
                <Report
                    result={result}
                    language={language}
                    expiresAt={market.expiresAt}
                />
            ) : (
                <div className={styles.blank}>
                    {tr
                        ? "Satış ile üretim arasındaki fark dengesizliği, düzeltilmiş plan ile üretim arasındaki fark KÜPST’yi belirler."
                        : "Output against sales determines imbalance. Output against the corrected plan determines KÜPST."}
                </div>
            )}
        </div>
    );
}

type ReportProps = { result: Result; language: Language; expiresAt: number };
function Report({ result, language, expiresAt }: ReportProps) {
    const t = labels(language);
    const tr = language === "tr";
    const { days, highest, summary } = result;
    const format = new Intl.NumberFormat(language, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    const money = (value: Parameters<typeof kurus>[0]) =>
        format.format(kurus(value)) + " TL";
    function total({ cost, priced, count }: Summary) {
        return (
            <div className={styles.total}>
                <strong>
                    {priced < count ? t.subtotal : t.combined} ·{" "}
                    {t.coverageText({ cost, priced, count })}
                </strong>
                {cost && (
                    <>
                        <output>{money(cost.combined)}</output>
                        <span>
                            {t.loss} · {money(cost.loss)}
                        </span>
                        <span>KÜPST · {money(cost.kupst)}</span>
                    </>
                )}
            </div>
        );
    }
    function line(hour: Hour) {
        const { day, clock, cost, gaps } = hour;
        return (
            <li key={day + clock}>
                <strong>
                    {day} {clock}
                </strong>{" "}
                {cost ? (
                    <>
                        {money(cost.combined)}
                        <small>
                            {t.loss} {money(cost.loss)} · KÜPST{" "}
                            {money(cost.kupst)}
                        </small>
                    </>
                ) : (
                    gaps.map((key) => t[key]).join(", ")
                )}
            </li>
        );
    }
    return (
        <div className={styles.stack}>
            <div aria-live="polite" className={shared.result}>
                {total(summary)}
                <p>{t.status(result)}</p>
            </div>
            <Download
                result={result}
                language={language}
                expiresAt={expiresAt}
            />
            {summary.priced < summary.count && (
                <strong>
                    {t.gaps} · {summary.count - summary.priced}{" "}
                    {tr
                        ? "saat hesap dışı. Günleri açın."
                        : "excluded. Expand days to inspect."}
                </strong>
            )}
            {highest.length > 0 && (
                <div>
                    <h2>{tr ? "En pahalı saatler" : "Costliest hours"}</h2>
                    <ol>{highest.map(line)}</ol>
                </div>
            )}
            <div>
                {days.map(({ day, hours, summary }) => (
                    <DayRows
                        key={day}
                        title={
                            <>
                                {day} · {t.coverageText(summary)}{" "}
                                {summary.priced < 24 ? t.subtotal : ""}{" "}
                                {summary.cost && money(summary.cost.combined)}
                            </>
                        }
                        render={() => (
                            <>
                                {total(summary)}
                                <ol>{hours.map(line)}</ol>
                            </>
                        )}
                    />
                ))}
            </div>
        </div>
    );
}

function DayRows({
    title,
    render,
}: {
    title: React.ReactNode;
    render: () => React.ReactNode;
}) {
    const [shown, show] = useState(false);
    return (
        <details onToggle={(event) => show(event.currentTarget.open)}>
            <summary>{title}</summary>
            {shown && render()}
        </details>
    );
}

function Download({ result, language, expiresAt }: ReportProps) {
    const [state, set] = useState<"ready" | "busy" | "failed">("ready");
    const active = useRef<Result | null>(null);
    useEffect(() => {
        active.current = result;
        return () => {
            active.current = null;
        };
    }, [result]);
    async function download() {
        set("busy");
        try {
            const [{ workbookBlob }, { costSheet }] = await Promise.all([
                import("@/lib/workbook"),
                import("./sheet"),
            ]);
            const blob = await workbookBlob(costSheet(result, language));
            if (active.current === result && performance.now() < expiresAt)
                saveFile(blob, `pyracast-${result.period}.xlsx`);
            set("ready");
        } catch {
            set("failed");
        }
    }
    return (
        <div className={kit.actions}>
            <button
                type="button"
                disabled={state === "busy"}
                onClick={() => void download()}
            >
                {language === "tr" ? "Excel indir" : "Download Excel"}
            </button>
            {state === "failed" && (
                <p>{language === "tr" ? "Tekrar deneyin." : "Try again."}</p>
            )}
        </div>
    );
}
