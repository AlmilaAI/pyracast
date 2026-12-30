"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { Language } from "@/i18n/language";
import { kupstRules } from "@/lib/kupst";
import {
    daysInMonth,
    fresh,
    freshnessMs,
    type MarketMonth,
    type ServedMarketMonth,
} from "@/lib/market-month";
import { ruleOn } from "@/lib/market-rules";
import { calculatorHubPath } from "@/lib/public-metadata";
import { saveFile } from "@/lib/save-file";
import { BelowFold } from "./below";
import {
    dayName,
    gapLabel,
    hourSpan,
    labels,
    monthName,
    pad2,
    problem,
} from "./copy";
import { exampleValues } from "./example";
import { fileGrid, parseGrid, textGrid, type Energy, type Grid } from "./input";
import { calculate, lira, type Plant, type Result } from "./model";
import { costliestHourOf, PicturePanel, topDayOf } from "./picture";
import styles from "./page.module.css";

type AcceptedEntry = {
    name: string;
    values: Map<number, Energy>;
    readCount: number;
};

type PendingAmbiguous = {
    name: string;
    month: string;
    values: Map<number, Energy>;
    readCount: number;
    separator: string;
};

function remainingMs(data: ServedMarketMonth) {
    const served = Date.parse(data.servedAt);
    return freshnessMs - Math.max(0, served - Date.parse(data.checked));
}

function missingGroups(result: Result, month: string, language: Language) {
    const out: { why: string; from: number; to: number }[] = [];
    for (const hour of result.missing) {
        const why = hour.gaps.map((g) => gapLabel(g, language)).join(", ");
        const prev = out[out.length - 1];
        if (prev && prev.why === why && prev.to === hour.index) prev.to++;
        else out.push({ why, from: hour.index, to: hour.index + 1 });
    }
    return out.map((g) => {
        const d = Math.floor(g.from / 24);
        const e = Math.floor((g.to - 1) / 24);
        const whole = g.from % 24 === 0 && g.to % 24 === 0;
        const text = whole
            ? d === e
                ? dayName(month, d, language)
                : `${d + 1}–${dayName(month, e, language)}`
            : d === e
              ? `${dayName(month, d, language)} ${hourSpan(g.from % 24, ((g.to - 1) % 24) + 1)}`
              : `${dayName(month, d, language)} ${pad2(g.from % 24)}:00 – ${dayName(month, e, language)} ${pad2(((g.to - 1) % 24) + 1)}:00`;
        return { ...g, text };
    });
}

function pctText(ratio: number, language: Language) {
    return new Intl.NumberFormat(language, {
        maximumFractionDigits: 2,
    }).format(ratio * 100);
}

const DownloadIcon = () => (
    <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
        <path
            d="M8 1.5v8m0 0L4.8 6.4M8 9.5l3.2-3.1M2 14h12"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
        />
    </svg>
);

const FileIcon = () => (
    <svg width="30" height="36" viewBox="0 0 30 36" aria-hidden="true">
        <path
            d="M2 2h17l9 9v23H2z"
            fill="var(--teal-65)"
            stroke="var(--forest)"
            strokeWidth="2"
            strokeLinejoin="round"
        />
        <path
            d="M8 17h14M8 22h14M8 27h14M15 17v10"
            stroke="var(--forest)"
            strokeWidth="1.6"
        />
    </svg>
);

// Verified fetch with server freshness guard + monotonic clock; retains previous prices on refresh failure.
function useMarketCache(
    month: string,
    initialMarket: ServedMarketMonth | null,
) {
    const [markets, setMarkets] = useState<Record<string, MarketMonth>>(() =>
        initialMarket ? { [initialMarket.month]: initialMarket } : {},
    );
    const ttlRef = useRef<Record<string, number>>(
        initialMarket
            ? { [initialMarket.month]: remainingMs(initialMarket) }
            : {},
    );
    const [failed, setFailed] = useState<Record<string, boolean>>({});
    const [attempt, setAttempt] = useState(0);
    const market = markets[month] ?? null;
    const hasMarket = !!market;

    useEffect(() => {
        let active = true;
        const controller = new AbortController();
        let timer: number | undefined;

        async function fetchVerified() {
            const requested = performance.now();
            const response = await fetch(`/market-month/${month}/`, {
                cache: "no-store",
                signal: controller.signal,
            });
            if (!response.ok) throw new Error();
            const data: ServedMarketMonth = await response.json();
            const served = Date.parse(data.servedAt);
            const remaining =
                freshnessMs - Math.max(0, served - Date.parse(data.checked));
            const expiresAt = requested + remaining;
            if (
                data.month !== month ||
                !fresh(data.checked, served) ||
                expiresAt <= performance.now() ||
                data.rows.length !== daysInMonth(month) * 24 ||
                !data.rules
            )
                throw new Error();
            return {
                data,
                delay: Math.max(1000, expiresAt - performance.now()),
            };
        }

        function schedule(delay: number) {
            window.clearTimeout(timer);
            timer = window.setTimeout(
                () => {
                    void (async () => {
                        try {
                            const { data, delay: nextDelay } =
                                await fetchVerified();
                            if (!active) return;
                            ttlRef.current[month] = nextDelay;
                            setMarkets((prev) => ({ ...prev, [month]: data }));
                            setFailed((prev) =>
                                prev[month]
                                    ? { ...prev, [month]: false }
                                    : prev,
                            );
                            schedule(nextDelay);
                        } catch {
                            if (!active) return;
                            schedule(60_000);
                        }
                    })();
                },
                Math.max(0, delay),
            );
        }

        if (hasMarket) {
            schedule(ttlRef.current[month] ?? freshnessMs);
        } else {
            void (async () => {
                try {
                    const { data, delay } = await fetchVerified();
                    if (!active) return;
                    ttlRef.current[month] = delay;
                    setMarkets((prev) => ({ ...prev, [month]: data }));
                    setFailed((prev) =>
                        prev[month] ? { ...prev, [month]: false } : prev,
                    );
                    schedule(delay);
                } catch {
                    if (!active || controller.signal.aborted) return;
                    setFailed((prev) => ({ ...prev, [month]: true }));
                }
            })();
        }

        return () => {
            active = false;
            controller.abort();
            window.clearTimeout(timer);
        };
    }, [month, attempt, hasMarket]);

    return {
        market,
        failed: !market && !!failed[month],
        retry: () => {
            setFailed((prev) => ({ ...prev, [month]: false }));
            setAttempt((n) => n + 1);
        },
    };
}

function PlantOptions({
    market,
    ruleDay,
    kind,
    manyFaults,
    faultThreshold,
    language,
    onKind,
    onFaults,
}: {
    market: MarketMonth | null;
    ruleDay: string;
    kind: Plant["kind"];
    manyFaults: boolean;
    faultThreshold: number | null;
    language: Language;
    onKind: (next: Plant["kind"]) => void;
    onFaults: (checked: boolean) => void;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const active = market
        ? kupstRules(
              market.rules,
              kind,
              kind === "licensed" && manyFaults,
              ruleDay,
          )
        : undefined;
    const summary = active
        ? kind === "storage"
            ? tr
                ? `KÜPST: depolamalı GES, %${pctText(active.tolerance.value, language)} tolerans, %${pctText(active.coefficient.value, language)} katsayı`
                : `KÜPST: storage-backed solar, ${pctText(active.tolerance.value, language)}% tolerance, ${pctText(active.coefficient.value, language)}% rate`
            : tr
              ? `KÜPST: lisanslı GES, %${pctText(active.tolerance.value, language)} tolerans, %${pctText(active.coefficient.value, language)} katsayı`
              : `KÜPST: licensed solar, ${pctText(active.tolerance.value, language)}% tolerance, ${pctText(active.coefficient.value, language)}% rate`
        : kind === "storage"
          ? tr
              ? "KÜPST: depolamalı GES"
              : "KÜPST: storage-backed solar"
          : tr
            ? "KÜPST: lisanslı GES"
            : "KÜPST: licensed solar";

    return (
        <details className={styles.plant}>
            <summary>
                <span>{summary}</span> <u>{tr ? "Değiştir" : "Change"}</u>
            </summary>
            <fieldset>
                <legend className={styles.sr}>
                    {tr ? "Santral" : "Plant"}
                </legend>
                <label>
                    <input
                        type="radio"
                        name="kind"
                        value="licensed"
                        checked={kind === "licensed"}
                        onChange={() => onKind("licensed")}
                    />
                    {t.licensed}
                </label>
                <label>
                    <input
                        type="radio"
                        name="kind"
                        value="storage"
                        checked={kind === "storage"}
                        onChange={() => onKind("storage")}
                    />
                    {t.storage}
                </label>
                {kind === "licensed" && faultThreshold !== null && (
                    <label>
                        <input
                            type="checkbox"
                            checked={manyFaults}
                            onChange={(e) => onFaults(e.target.checked)}
                        />
                        {tr
                            ? `Bu ay ${faultThreshold} veya daha fazla arıza kaydı var`
                            : `${faultThreshold} or more fault entries this month`}
                    </label>
                )}
            </fieldset>
        </details>
    );
}

function MissingList({
    result,
    month,
    language,
    onGo,
}: {
    result: Result;
    month: string;
    language: Language;
    onGo: (hourIndex: number) => void;
}) {
    const tr = language === "tr";
    const groups = useMemo(
        () => missingGroups(result, month, language),
        [result, month, language],
    );
    if (!groups.length) return null;
    const count = result.missing.length;
    return (
        <div className={styles.miss}>
            <b>
                {tr
                    ? `${count} saat hesaba katılmadı`
                    : count === 1
                      ? "1 hour left out"
                      : `${count} hours left out`}
            </b>
            <ul>
                {groups.slice(0, 6).map((g) => (
                    <li key={`${g.from}-${g.to}`}>
                        <button
                            type="button"
                            className={styles.link}
                            onClick={() => onGo(g.from)}
                        >
                            {g.text}
                        </button>
                        <span>{g.why}</span>
                    </li>
                ))}
                {groups.length > 6 && (
                    <li>
                        {tr
                            ? `ve ${groups.length - 6} aralık daha, tamamı Excel'de`
                            : `and ${groups.length - 6} more ${groups.length - 6 === 1 ? "range" : "ranges"}, all in the Excel file`}
                    </li>
                )}
            </ul>
        </div>
    );
}

function totalHeading(
    result: Result | null,
    own: AcceptedEntry | null,
    tr: boolean,
    f0: Intl.NumberFormat,
) {
    if (!result)
        return own
            ? tr
                ? "Toplam"
                : "Total"
            : tr
              ? "Örnek toplam"
              : "Example total";
    if (result.summary.priced === 0)
        return tr ? "Hesaplanan saat yok" : "No hours priced";
    if (result.summary.priced < result.summary.count)
        return tr
            ? `${f0.format(result.summary.priced)} saatin toplamı`
            : `Total of ${f0.format(result.summary.priced)} hours`;
    return own
        ? tr
            ? "Toplam"
            : "Total"
        : tr
          ? "Örnek toplam"
          : "Example total";
}

function OwnCard({
    language,
    month,
    own,
    otherSavedMonths,
    movedFrom,
    pasteText,
    readingFile,
    pending,
    error,
    dragOver,
    busyTemplate,
    busyExport,
    hasResult,
    f0,
    onTemplate,
    onExport,
    onOpenClick,
    onOpenSavedMonth,
    onPaste,
    onConfirmPending,
    onRemove,
}: {
    language: Language;
    month: string;
    own: AcceptedEntry | null;
    otherSavedMonths: readonly string[];
    movedFrom: string | null;
    pasteText: string;
    readingFile: boolean;
    pending: PendingAmbiguous | null;
    error: string | null;
    dragOver: boolean;
    busyTemplate: boolean;
    busyExport: boolean;
    hasResult: boolean;
    f0: Intl.NumberFormat;
    onTemplate: () => void;
    onExport: () => void;
    onOpenClick: () => void;
    onOpenSavedMonth: (m: string) => void;
    onPaste: (text: string) => void;
    onConfirmPending: () => void;
    onRemove: () => void;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const dayCount = daysInMonth(month);
    const previewDates = [10, 11].map((h) =>
        tr
            ? `01.${month.slice(5)}.${month.slice(0, 4)} ${h}:00`
            : `${month}-01 ${h}:00`,
    );

    const feedback = (
        <>
            {readingFile && (
                <p className={styles.quiet}>{tr ? "Okunuyor…" : "Reading…"}</p>
            )}
            {pending && (
                <label className={styles.confirm}>
                    <input
                        type="checkbox"
                        checked={false}
                        onChange={onConfirmPending}
                    />
                    {tr
                        ? `“${pending.separator}” ondalık ayırıcıdır`
                        : `“${pending.separator}” is the decimal separator`}
                </label>
            )}
            {error && (
                <p className={styles.err} role="alert">
                    {error}
                </p>
            )}
        </>
    );

    if (own) {
        return (
            <div
                className={styles.drop}
                data-over={dragOver ? "true" : "false"}
            >
                <div className={styles.file}>
                    <FileIcon />
                    <div>
                        <span>{own.name}</span>
                        <small>
                            {monthName(month, language)},{" "}
                            {tr
                                ? `${f0.format(own.readCount)} saat okundu`
                                : `${f0.format(own.readCount)} ${own.readCount === 1 ? "hour" : "hours"} read`}
                        </small>
                    </div>
                </div>
                {movedFrom === month && (
                    <p className={styles.quiet}>
                        {tr
                            ? `Dosyanız ${monthName(month, language)} için, ay buna göre değişti.`
                            : `Your file is for ${monthName(month, language)}, so the month changed.`}
                    </p>
                )}
                <div className={styles.go}>
                    <button
                        type="button"
                        className={`${styles.btn} ${styles.main}`}
                        disabled={!hasResult || busyExport}
                        onClick={onExport}
                    >
                        <DownloadIcon />
                        {tr
                            ? "Sonucu Excel'e indir"
                            : "Download result in Excel"}
                    </button>
                    <button
                        type="button"
                        className={styles.btn}
                        onClick={onOpenClick}
                    >
                        {tr ? "Başka dosya açın" : "Open another file"}
                    </button>
                </div>
                <p className={`${styles.quiet} ${styles.quietRow}`}>
                    <span>
                        {tr
                            ? "Rakamlarınız bu cihazda kalır."
                            : "Your figures stay on this device."}
                    </span>
                    <button
                        type="button"
                        className={styles.link}
                        onClick={onRemove}
                    >
                        {tr ? "Sil, örneğe dön" : "Remove, back to example"}
                    </button>
                </p>
                {feedback}
            </div>
        );
    }

    return (
        <div className={styles.drop} data-over={dragOver ? "true" : "false"}>
            <h2>
                {tr ? "Kendi ayınızı hesaplayın" : "Work out your own month"}
            </h2>
            <p className={`${styles.quiet} ${styles.subQuiet}`}>
                {tr
                    ? `${monthName(month, language)} saatleri hazır, üç sütunu doldurun.`
                    : `The hours of ${monthName(month, language)} are ready, fill in three columns.`}
            </p>
            <table className={styles.sheet} aria-hidden="true">
                <thead>
                    <tr>
                        <th>{t.hour}</th>
                        <th>{t.sold}</th>
                        <th>{t.plan}</th>
                        <th>{t.output}</th>
                    </tr>
                </thead>
                <tbody>
                    {previewDates.map((stamp) => (
                        <tr key={stamp}>
                            <td>{stamp}</td>
                            <td />
                            <td />
                            <td />
                        </tr>
                    ))}
                </tbody>
            </table>
            <div className={styles.go}>
                <button
                    type="button"
                    className={`${styles.btn} ${styles.main}`}
                    disabled={busyTemplate}
                    onClick={onTemplate}
                >
                    <DownloadIcon />
                    {tr ? "Excel şablonunu indir" : "Download Excel template"}
                </button>
                <button
                    type="button"
                    className={styles.btn}
                    onClick={onOpenClick}
                >
                    {tr ? "Dosyanızı açın" : "Open your file"}
                </button>
            </div>
            <p className={styles.quiet}>
                <span className={styles.drophint}>
                    {tr
                        ? "Dosyayı sayfaya da bırakabilirsiniz. "
                        : "You can also drop the file on the page. "}
                </span>
                {tr
                    ? "Rakamlarınız bu cihazda kalır."
                    : "Your figures stay on this device."}
            </p>
            {otherSavedMonths.length > 0 && (
                <p className={styles.stay}>
                    {otherSavedMonths.map((m) => (
                        <span key={m}>
                            {tr
                                ? `${monthName(m, language)} dosyanız duruyor. `
                                : `Your ${monthName(m, language)} file is still here. `}
                            <button
                                type="button"
                                className={styles.link}
                                onClick={() => onOpenSavedMonth(m)}
                            >
                                {tr ? "Aç" : "Open"}
                            </button>
                        </span>
                    ))}
                </p>
            )}
            <details className={styles.fold}>
                <summary>
                    {tr ? "Excel'den yapıştırın" : "Paste from Excel"}
                </summary>
                <label htmlFor="paste">
                    {tr
                        ? `Satış, KGÜP ve üretim (MWh): 00:00'dan başlayan ${dayCount * 24} satır`
                        : `Sale, KGÜP and output (MWh): ${dayCount * 24} rows starting at 00:00`}
                </label>
                <textarea
                    id="paste"
                    spellCheck={false}
                    autoComplete="off"
                    autoCapitalize="off"
                    value={pasteText}
                    onChange={(e) => onPaste(e.target.value)}
                />
            </details>
            <details className={styles.fold}>
                <summary>
                    {tr
                        ? "Rakamları nereden alırım?"
                        : "Where do I find these?"}
                </summary>
                <dl className={styles.from}>
                    <div>
                        <dt>{t.sold}</dt>
                        <dd>
                            {tr
                                ? "GÖP, GİP ve ikili anlaşmalarla o saat için net satışınız."
                                : "Your net sale for the hour, day-ahead, intraday and bilateral."}
                        </dd>
                    </div>
                    <div>
                        <dt>{t.plan}</dt>
                        <dd>
                            {tr
                                ? "Son planınız, varsa talimatlarla düzeltilmiş hali."
                                : "Your last plan, corrected for instructions if any."}
                        </dd>
                    </div>
                    <div>
                        <dt>{t.output}</dt>
                        <dd>{t.outputBasis(month)}</dd>
                    </div>
                </dl>
            </details>
            {feedback}
        </div>
    );
}

function useWindowDrop(onFile: (file: File | undefined) => void) {
    const [dragOver, setDragOver] = useState(false);
    const handlerRef = useRef(onFile);
    useEffect(() => {
        handlerRef.current = onFile;
    });
    useEffect(() => {
        let over = 0;
        const onEnter = (e: DragEvent) => {
            e.preventDefault();
            over++;
            setDragOver(true);
        };
        const onLeave = () => {
            if (--over <= 0) {
                over = 0;
                setDragOver(false);
            }
        };
        const onOver = (e: DragEvent) => e.preventDefault();
        const onDrop = (e: DragEvent) => {
            e.preventDefault();
            over = 0;
            setDragOver(false);
            handlerRef.current(e.dataTransfer?.files[0]);
        };
        window.addEventListener("dragenter", onEnter);
        window.addEventListener("dragleave", onLeave);
        window.addEventListener("dragover", onOver);
        window.addEventListener("drop", onDrop);
        return () => {
            window.removeEventListener("dragenter", onEnter);
            window.removeEventListener("dragleave", onLeave);
            window.removeEventListener("dragover", onOver);
            window.removeEventListener("drop", onDrop);
        };
    }, []);
    return dragOver;
}

function AnswerTotals({
    language,
    month,
    own,
    result,
    f0,
}: {
    language: Language;
    month: string;
    own: AcceptedEntry | null;
    result: Result | null;
    f0: Intl.NumberFormat;
}) {
    const tr = language === "tr";
    const t = labels(language);
    const tl = (v: number) => `${f0.format(v)} TL`;
    const totalCost = result?.summary.cost ?? null;
    const rounded = totalCost ? lira(totalCost.loss, totalCost.kupst) : null;
    const perMwh =
        totalCost && result && result.summary.producedMwh.gt(0)
            ? totalCost.combined
                  .div(result.summary.producedMwh)
                  .round(0, 1)
                  .toNumber()
            : null;
    const yearStr = month.slice(0, 4);
    const imbSubtitle = result?.imbalanceProvisional
        ? tr
            ? `Enerji dengesizliği, ${yearStr} kuralı kesinleşmedi`
            : `Imbalance, ${yearStr} rule not final`
        : tr
          ? "Enerji dengesizliği"
          : "Imbalance";
    const kupstSubtitle = result?.kupstProvisional
        ? tr
            ? `KÜPST, ${yearStr} kuralı kesinleşmedi`
            : `KÜPST, ${yearStr} rule not final`
        : "KÜPST";

    return (
        <div aria-live="polite">
            <div className={styles.total}>
                <span>{totalHeading(result, own, tr, f0)}</span>
                {rounded && <output>{tl(rounded[2])}</output>}
                {perMwh !== null && (
                    <p>
                        {tr
                            ? `Üretilen MWh başına ${tl(perMwh)}`
                            : `TRY ${f0.format(perMwh)} per MWh produced`}
                    </p>
                )}
            </div>
            <ul className={styles.two}>
                <li>
                    <i className={styles.sale} aria-hidden="true" />
                    <span>
                        <b>{t.loss}</b>
                        <small>{imbSubtitle}</small>
                    </span>
                    <strong>{rounded ? tl(rounded[0]) : "—"}</strong>
                </li>
                <li>
                    <i className={styles.plan} aria-hidden="true" />
                    <span>
                        <b>{t.kupst}</b>
                        <small>{kupstSubtitle}</small>
                    </span>
                    <strong>{rounded ? tl(rounded[1]) : "—"}</strong>
                </li>
            </ul>
        </div>
    );
}

function AnswerSection({
    language,
    month,
    months,
    files,
    own,
    market,
    marketFailed,
    result,
    ruleDay,
    kind,
    manyFaults,
    faultThreshold,
    busyExport,
    f0,
    onMonth,
    onRetry,
    onKind,
    onFaults,
    onGo,
    onExport,
}: {
    language: Language;
    month: string;
    months: readonly string[];
    files: Map<string, AcceptedEntry>;
    own: AcceptedEntry | null;
    market: MarketMonth | null;
    marketFailed: boolean;
    result: Result | null;
    ruleDay: string;
    kind: Plant["kind"];
    manyFaults: boolean;
    faultThreshold: number | null;
    busyExport: boolean;
    f0: Intl.NumberFormat;
    onMonth: (m: string) => void;
    onRetry: () => void;
    onKind: (k: Plant["kind"]) => void;
    onFaults: (v: boolean) => void;
    onGo: (idx: number) => void;
    onExport: () => void;
}) {
    const tr = language === "tr";
    const t = labels(language);

    return (
        <>
            <h1>
                {tr ? (
                    <>
                        Bir ayın sapması <em>kaça mal oldu?</em>
                    </>
                ) : (
                    <>
                        A month of deviations, <em>what did it cost?</em>
                    </>
                )}
            </h1>

            <div className={styles.which}>
                <select
                    id="month-select"
                    aria-label={tr ? "Ay" : "Month"}
                    value={month}
                    onChange={(e) => onMonth(e.target.value)}
                >
                    {months.map((m) => (
                        <option key={m} value={m}>
                            {monthName(m, language)}
                            {files.has(m) && m !== month
                                ? tr
                                    ? " · dosyanız"
                                    : " · your file"
                                : ""}
                        </option>
                    ))}
                </select>
                <span>
                    {own ? (
                        <b>{tr ? "Sizin rakamlarınız" : "Your figures"}</b>
                    ) : (
                        <>
                            <b className={styles.ex}>
                                {tr ? "Örnek" : "Example"}
                            </b>{" "}
                            {tr ? "10 MW GES" : "10 MW solar plant"}
                        </>
                    )}
                </span>
            </div>

            {marketFailed && (
                <p className={styles.err} role="alert">
                    {tr
                        ? "Fiyatlar şu an alınamadı."
                        : "Prices are not available right now."}{" "}
                    <button
                        type="button"
                        className={styles.link}
                        onClick={onRetry}
                    >
                        {tr ? "Yeniden dene" : "Try again"}
                    </button>
                </p>
            )}

            <AnswerTotals
                language={language}
                month={month}
                own={own}
                result={result}
                f0={f0}
            />

            {own && (
                <PlantOptions
                    market={market}
                    ruleDay={ruleDay}
                    kind={kind}
                    manyFaults={manyFaults}
                    faultThreshold={faultThreshold}
                    language={language}
                    onKind={onKind}
                    onFaults={onFaults}
                />
            )}

            <p className={styles.est}>{t.scope(!!own && kind === "storage")}</p>

            {result && (
                <MissingList
                    result={result}
                    month={month}
                    language={language}
                    onGo={onGo}
                />
            )}

            {!own ? (
                <a className={`${styles.link} ${styles.jump}`} href="#own">
                    {tr
                        ? "Kendi ayınızı hesaplayın ↓"
                        : "Work out your own month ↓"}
                </a>
            ) : (
                result && (
                    <button
                        type="button"
                        className={`${styles.link} ${styles.jump}`}
                        disabled={busyExport}
                        onClick={onExport}
                    >
                        {tr
                            ? "Sonucu Excel'e indir ↓"
                            : "Download result in Excel ↓"}
                    </button>
                )
            )}
        </>
    );
}

export function Desk({
    language,
    current,
    initialMonth,
    months,
    initialMarket,
}: {
    language: Language;
    current: string;
    initialMonth: string;
    months: readonly string[];
    initialMarket: ServedMarketMonth | null;
}) {
    const tr = language === "tr";
    const f0 = useMemo(
        () => new Intl.NumberFormat(language, { maximumFractionDigits: 0 }),
        [language],
    );
    const f1 = useMemo(
        () =>
            new Intl.NumberFormat(language, {
                minimumFractionDigits: 1,
                maximumFractionDigits: 1,
            }),
        [language],
    );
    const f2 = useMemo(
        () =>
            new Intl.NumberFormat(language, {
                minimumFractionDigits: 2,
                maximumFractionDigits: 2,
            }),
        [language],
    );
    const fMwh = useMemo(
        () =>
            new Intl.NumberFormat(language, {
                minimumFractionDigits: 2,
                maximumFractionDigits: 3,
            }),
        [language],
    );

    const [month, setMonth] = useState(initialMonth);
    const {
        market,
        failed: marketFailed,
        retry,
    } = useMarketCache(month, initialMarket);
    const [files, setFiles] = useState<Map<string, AcceptedEntry>>(
        () => new Map(),
    );
    const [kind, setKind] = useState<Plant["kind"]>("licensed");
    const [manyFaults, setManyFaults] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [pending, setPending] = useState<PendingAmbiguous | null>(null);
    const [movedFrom, setMovedFrom] = useState<string | null>(null);
    const [pasteText, setPasteText] = useState("");
    const [readingFile, setReadingFile] = useState(false);
    const [busyExport, setBusyExport] = useState(false);
    const [busyTemplate, setBusyTemplate] = useState(false);

    const fileInputRef = useRef<HTMLInputElement>(null);
    const pictureRef = useRef<HTMLElement>(null);
    const answerRef = useRef<HTMLElement>(null);
    const fileRevision = useRef(0);
    const activeResultRef = useRef<Result | null>(null);

    const own = files.get(month) ?? null;
    const exampleMap = useMemo(() => exampleValues(month), [month]);
    const monthFirstDay = `${month}-01`;
    const faultThreshold = market
        ? (ruleOn(market.rules, "kupst.manyFaults", monthFirstDay)?.value ??
          null)
        : null;

    const plant: Plant = useMemo(() => {
        if (!own) return { kind: "licensed", faults: 0 };
        if (kind === "storage") return { kind: "storage" };
        return {
            kind: "licensed",
            faults: manyFaults ? (faultThreshold ?? 30) : 0,
        };
    }, [own, kind, manyFaults, faultThreshold]);

    const result = useMemo(
        () =>
            market
                ? calculate(
                      market,
                      month,
                      plant,
                      own ? own.values : exampleMap,
                      current,
                  )
                : null,
        [market, month, plant, own, exampleMap, current],
    );

    useEffect(() => {
        activeResultRef.current = result;
        return () => {
            activeResultRef.current = null;
        };
    }, [result]);

    const [pick, setPick] = useState<{
        month: string;
        own: AcceptedEntry | null;
        day: number;
        hour: number;
    } | null>(null);
    const samePick = pick !== null && pick.month === month && pick.own === own;
    const activeDayIndex = !result
        ? 0
        : samePick
          ? Math.min(pick.day, result.days.length - 1)
          : topDayOf(result);
    const requestedHour = !result
        ? 12
        : samePick
          ? pick.hour
          : costliestHourOf(result.days[activeDayIndex]!);

    function go(hourIndex: number, scroll = false) {
        if (!result) return;
        const d = Math.min(
            result.days.length - 1,
            Math.max(0, Math.floor(hourIndex / 24)),
        );
        setPick({ month, own, day: d, hour: ((hourIndex % 24) + 24) % 24 });
        const el = pictureRef.current;
        if (!scroll || !el) return;
        const rect = el.getBoundingClientRect();
        if (rect.top < 0 || rect.bottom > window.innerHeight) {
            el.scrollIntoView({
                behavior: window.matchMedia("(prefers-reduced-motion: reduce)")
                    .matches
                    ? "auto"
                    : "smooth",
                block: "start",
            });
        }
    }

    function commitEntry(
        targetMonth: string,
        name: string,
        values: Map<number, Energy>,
        readCount: number,
    ) {
        const moved = targetMonth !== month;
        setFiles((prev) => {
            const next = new Map(prev);
            next.set(targetMonth, { name, values, readCount });
            return next;
        });
        setError(null);
        setPending(null);
        setPasteText("");
        setMovedFrom(moved ? targetMonth : null);
        if (moved) setMonth(targetMonth);
        if (
            answerRef.current &&
            answerRef.current.getBoundingClientRect().top < 0
        )
            answerRef.current.scrollIntoView();
    }

    function processGrid(grid: Grid, name: string) {
        try {
            const parsed = parseGrid(grid, month, months);
            if (parsed.ambiguous) {
                setError(null);
                setPending({
                    name,
                    month: parsed.month,
                    values: parsed.values,
                    readCount: parsed.readCount,
                    separator: parsed.ambiguous,
                });
                return;
            }
            commitEntry(parsed.month, name, parsed.values, parsed.readCount);
        } catch (err) {
            setPending(null);
            setError(problem(err, language, month));
        }
    }

    async function handleFile(file: File | undefined) {
        if (!file) return;
        const rev = ++fileRevision.current;
        setReadingFile(true);
        setError(null);
        setPending(null);
        try {
            const grid = await fileGrid(file);
            if (rev !== fileRevision.current) return;
            setReadingFile(false);
            processGrid(grid, file.name);
        } catch (err) {
            if (rev !== fileRevision.current) return;
            setReadingFile(false);
            setError(problem(err, language, month));
        }
    }

    const dragOver = useWindowDrop((file) => {
        void handleFile(file);
    });

    async function downloadTemplate() {
        setBusyTemplate(true);
        try {
            const [{ workbookBlob }, { templateSheet }] = await Promise.all([
                import("@/lib/workbook"),
                import("./sheet"),
            ]);
            saveFile(
                await workbookBlob(templateSheet(month, language)),
                tr
                    ? `pyracast-sablon-${month}.xlsx`
                    : `pyracast-template-${month}.xlsx`,
            );
        } catch {
            setError(
                tr
                    ? "Şablon indirilemedi. Yeniden deneyin."
                    : "Could not create template. Try again.",
            );
        } finally {
            setBusyTemplate(false);
        }
    }

    async function downloadResult() {
        const snapshot = result;
        if (!snapshot) return;
        setBusyExport(true);
        try {
            const [{ workbookBlob }, { costSheet }] = await Promise.all([
                import("@/lib/workbook"),
                import("./sheet"),
            ]);
            const blob = await workbookBlob(costSheet(snapshot, language));
            if (activeResultRef.current === snapshot)
                saveFile(
                    blob,
                    tr
                        ? `pyracast-sapma-${snapshot.period}.xlsx`
                        : `pyracast-deviation-${snapshot.period}.xlsx`,
                );
        } catch {
            setError(
                tr
                    ? "Excel dosyası hazırlanamadı. Yeniden deneyin."
                    : "Could not prepare Excel file. Try again.",
            );
        } finally {
            setBusyExport(false);
        }
    }

    function selectMonth(nextMonth: string) {
        setMovedFrom(null);
        setError(null);
        setPending(null);
        setMonth(nextMonth);
    }

    const ruleDay = result?.days[activeDayIndex]?.day ?? monthFirstDay;
    const priceFloor = market
        ? (ruleOn(market.rules, "kupst.priceFloor", ruleDay)?.value ?? null)
        : null;
    const otherSavedMonths = useMemo(
        () => [...files.keys()].filter((m) => m !== month),
        [files, month],
    );

    return (
        <main className={styles.page} id="main-content" tabIndex={-1}>
            <nav
                className={styles.crumb}
                aria-label={tr ? "Sayfa menüsü" : "Breadcrumb"}
            >
                <a href={calculatorHubPath}>
                    {tr ? "← Hesaplayıcılar" : "← Calculators"}
                </a>
            </nav>

            <div className={styles.lead}>
                <section
                    className={styles.answer}
                    ref={answerRef}
                    aria-label={tr ? "Sonuç" : "Result"}
                >
                    <AnswerSection
                        language={language}
                        month={month}
                        months={months}
                        files={files}
                        own={own}
                        market={market}
                        marketFailed={marketFailed}
                        result={result}
                        ruleDay={ruleDay}
                        kind={kind}
                        manyFaults={manyFaults}
                        faultThreshold={faultThreshold}
                        busyExport={busyExport}
                        f0={f0}
                        onMonth={selectMonth}
                        onRetry={retry}
                        onKind={setKind}
                        onFaults={setManyFaults}
                        onGo={(idx) => go(idx, true)}
                        onExport={() => void downloadResult()}
                    />
                </section>

                <section
                    className={styles.picture}
                    id="picture"
                    ref={pictureRef}
                    aria-label={tr ? "Günler ve saatler" : "Days and hours"}
                >
                    {result && (
                        <PicturePanel
                            result={result}
                            month={month}
                            language={language}
                            activeDayIndex={activeDayIndex}
                            requestedHour={requestedHour}
                            onSelect={(day, hour) =>
                                setPick({ month, own, day, hour })
                            }
                            f0={f0}
                            f1={f1}
                            f2={f2}
                            fMwh={fMwh}
                        />
                    )}
                </section>

                <section className={styles.own} id="own">
                    <OwnCard
                        language={language}
                        month={month}
                        own={own}
                        otherSavedMonths={otherSavedMonths}
                        movedFrom={movedFrom}
                        pasteText={pasteText}
                        readingFile={readingFile}
                        pending={pending}
                        error={error}
                        dragOver={dragOver}
                        busyTemplate={busyTemplate}
                        busyExport={busyExport}
                        hasResult={!!result}
                        f0={f0}
                        onTemplate={() => void downloadTemplate()}
                        onExport={() => void downloadResult()}
                        onOpenClick={() => fileInputRef.current?.click()}
                        onOpenSavedMonth={selectMonth}
                        onPaste={(value) => {
                            fileRevision.current++;
                            setReadingFile(false);
                            setPasteText(value);
                            if (!value.trim()) {
                                setError(null);
                                setPending(null);
                                return;
                            }
                            try {
                                processGrid(
                                    textGrid(value),
                                    tr
                                        ? "Yapıştırılan rakamlar"
                                        : "Pasted figures",
                                );
                            } catch (err) {
                                setPending(null);
                                setError(problem(err, language, month));
                            }
                        }}
                        onConfirmPending={() => {
                            if (pending)
                                commitEntry(
                                    pending.month,
                                    pending.name,
                                    pending.values,
                                    pending.readCount,
                                );
                        }}
                        onRemove={() => {
                            fileRevision.current++;
                            setReadingFile(false);
                            setError(null);
                            setPending(null);
                            setMovedFrom(null);
                            setFiles((prev) => {
                                const next = new Map(prev);
                                next.delete(month);
                                return next;
                            });
                        }}
                    />
                    <input
                        ref={fileInputRef}
                        type="file"
                        accept=".xlsx,.csv,.tsv,.txt"
                        hidden
                        onChange={(e) => {
                            const file = e.target.files?.[0];
                            e.target.value = "";
                            void handleFile(file);
                        }}
                    />
                </section>
            </div>

            <BelowFold
                result={result}
                market={market}
                month={month}
                language={language}
                priceFloor={priceFloor}
                onGo={(idx) => go(idx, true)}
                f0={f0}
                f2={f2}
            />
        </main>
    );
}
