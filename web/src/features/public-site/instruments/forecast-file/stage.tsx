"use client";

import {
    useCallback,
    useMemo,
    useRef,
    useState,
    useSyncExternalStore,
} from "react";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import {
    QUICK_TEST_CASES,
    SAMPLE_CAVEAT,
    SAMPLE_HOURS,
    SAMPLE_PLANT,
    SAMPLE_XLSX_FILENAME,
    SAMPLE_XLSX_PATH,
    buildPlanColumn,
    validatePastedColumn,
    type PasteLocaleChoice,
    type ValidationStatus,
} from "./model";
import styles from "./page.module.css";

const kgupGuidePath = guidePath(instrumentSlugs["kgup-instrument"]);

const noopSubscribe = () => () => {};
function useClientEnabled(): boolean {
    return useSyncExternalStore(
        noopSubscribe,
        () => true,
        () => false,
    );
}

type CopyState =
    | { kind: "idle" }
    | { kind: "copied"; seq: number }
    | { kind: "failed"; text: string };

type ShareState =
    { kind: "idle" } | { kind: "copied"; seq: number } | { kind: "failed" };

const STATUS_BADGE: Record<ValidationStatus, string> = {
    empty: "Hazır",
    exact: "✓ Örnek sütun 24/24",
    rounding: "~ Yuvarlama farkı",
    ambiguous: "? Yerel ayar onayı",
    mismatch: "✕ Uyumsuzluk",
};

export function ForecastFileStage() {
    const enabled = useClientEnabled();
    const planText = useMemo(() => buildPlanColumn(SAMPLE_HOURS), []);
    const canCopy = planText !== null;

    const [copyState, setCopyState] = useState<CopyState>({ kind: "idle" });
    const [shareState, setShareState] = useState<ShareState>({ kind: "idle" });
    const [pastedText, setPastedText] = useState("");
    const [localeChoice, setLocaleChoice] = useState<PasteLocaleChoice>("auto");

    const copySeqRef = useRef(0);
    const shareSeqRef = useRef(0);

    const validation = useMemo(
        () => validatePastedColumn(pastedText, localeChoice),
        [pastedText, localeChoice],
    );

    const diffByHour = useMemo(() => {
        const map = new Map<number, "rounding" | "separator" | "mismatch">();
        for (const diff of validation.diffs) {
            if (diff.status !== "match") map.set(diff.hour, diff.status);
        }
        return map;
    }, [validation.diffs]);

    const handleCopyColumn = useCallback(async () => {
        if (!planText) return;
        const seq = ++copySeqRef.current;
        try {
            if (!navigator.clipboard?.writeText) {
                throw new Error("clipboard unavailable");
            }
            await navigator.clipboard.writeText(planText);
            if (seq === copySeqRef.current) {
                setCopyState({ kind: "copied", seq });
            }
        } catch {
            if (seq === copySeqRef.current) {
                setCopyState({ kind: "failed", text: planText });
            }
        }
    }, [planText]);

    const handleShareCleanUrl = useCallback(async () => {
        const seq = ++shareSeqRef.current;
        const cleanUrl = `${window.location.origin}${forecastFilePath}`;
        try {
            if (!navigator.clipboard?.writeText) {
                throw new Error("clipboard unavailable");
            }
            await navigator.clipboard.writeText(cleanUrl);
            if (seq === shareSeqRef.current) {
                setShareState({ kind: "copied", seq });
            }
        } catch {
            if (seq === shareSeqRef.current) {
                setShareState({ kind: "failed" });
            }
        }
    }, []);

    const handlePasteChange = useCallback((nextText: string) => {
        setPastedText(nextText);
        setLocaleChoice("auto");
    }, []);

    const applyQuickCase = useCallback((text: string) => {
        setPastedText(text);
        setLocaleChoice("auto");
    }, []);

    const showLocalePrompt =
        validation.needsLocaleConfirmation ||
        (localeChoice !== "auto" && pastedText.trim().length > 0);

    return (
        <section
            id="tahmin-dosyasi-testi"
            className={styles.stage}
            aria-label="24 saatlik tahmin sütunu ve Excel yapıştırma doğrulayıcısı"
            data-stage=""
        >
            <div className={styles.validatorColumn}>
                <div className={styles.card}>
                    <div className={styles.cardHeader}>
                        <strong
                            className={styles.exampleBadge}
                            data-testid="state-badge"
                        >
                            Örnek · 24 saat, {SAMPLE_PLANT.dailyTotalLabelTr}{" "}
                            MWh
                        </strong>
                    </div>

                    <div className={styles.actionRow}>
                        <button
                            type="button"
                            className={styles.primaryButton}
                            disabled={!enabled || !canCopy}
                            onClick={() => {
                                void handleCopyColumn();
                            }}
                        >
                            24 saati kopyala
                        </button>
                        <a
                            className={styles.secondaryLink}
                            href={SAMPLE_XLSX_PATH}
                            download={SAMPLE_XLSX_FILENAME}
                        >
                            Örnek Excel&apos;i indir
                        </a>
                    </div>

                    <div
                        className={styles.statusRow}
                        data-empty={
                            copyState.kind === "idle" &&
                            shareState.kind === "idle"
                                ? "true"
                                : undefined
                        }
                    >
                        <span
                            className={styles.copyStatus}
                            role="status"
                            aria-label="Sütun kopyalama durumu"
                            data-state={copyState.kind}
                        >
                            {copyState.kind === "copied"
                                ? `24 saatlik sütun kopyalandı.${copyState.seq % 2 === 0 ? "\u00a0" : ""}`
                                : copyState.kind === "failed"
                                  ? "Kopyalanamadı. Aşağıdaki 24 satırı seçip kopyalayın."
                                  : ""}
                        </span>
                        <span
                            className={styles.copyStatus}
                            role="status"
                            aria-label="Bağlantı paylaşım durumu"
                            data-state={shareState.kind}
                        >
                            {shareState.kind === "copied"
                                ? `Sayfa bağlantısı kopyalandı (yalnız örnek sayfa).${shareState.seq % 2 === 0 ? "\u00a0" : ""}`
                                : shareState.kind === "failed"
                                  ? "Bağlantı kopyalanamadı. Adres çubuğundan paylaşabilirsiniz."
                                  : ""}
                        </span>
                    </div>

                    {copyState.kind === "failed" && (
                        <div className={styles.fallbackBox}>
                            <label
                                htmlFor="manual-plan-column"
                                className={styles.fallbackLabel}
                            >
                                Kopyalanacak 24 saatlik tahmin sütunu
                            </label>
                            <textarea
                                id="manual-plan-column"
                                className={styles.fallbackArea}
                                readOnly
                                rows={8}
                                value={copyState.text}
                                onFocus={(event) =>
                                    event.currentTarget.select()
                                }
                            />
                        </div>
                    )}

                    <div className={styles.validatorBody}>
                        <div className={styles.fieldBlock}>
                            <label
                                htmlFor="paste-back-input"
                                className={styles.fieldLabel}
                            >
                                Excel&apos;den geri yapıştırın (24 saat, MWh)
                            </label>
                            <textarea
                                id="paste-back-input"
                                className={styles.pasteArea}
                                value={pastedText}
                                onChange={(event) =>
                                    handlePasteChange(event.target.value)
                                }
                                placeholder={
                                    "0,000\n0,000\n...\n5,729\n...\n0,000"
                                }
                                spellCheck={false}
                                autoComplete="off"
                                rows={4}
                            />
                        </div>

                        <div
                            className={styles.verdictCard}
                            role="status"
                            aria-label="Yapıştırma doğrulama sonucu"
                            data-status={validation.status}
                            data-issue={validation.primaryIssue}
                            data-testid="paste-verdict"
                        >
                            <div className={styles.verdictHead}>
                                <strong className={styles.verdictTitle}>
                                    {validation.headline}
                                </strong>
                                <span className={styles.verdictBadge}>
                                    {STATUS_BADGE[validation.status]}
                                </span>
                            </div>
                            <p className={styles.verdictDetail}>
                                {validation.detail}
                            </p>
                            {validation.multiColumnExtracted &&
                                validation.comparedColumn !== null && (
                                    <p className={styles.verdictNote}>
                                        {validation.skippedRightColumns > 0
                                            ? `Çok sütunlu tablo algılandı; yalnız ${validation.comparedColumn}. sütundaki değerler karşılaştırıldı, sağındaki ${validation.skippedRightColumns} dolu ancak sayısal olmayan sütun atlandı.`
                                            : `Çok sütunlu tablo algılandı; yalnız ${validation.comparedColumn}. sütundaki MWh değerleri karşılaştırıldı.`}
                                    </p>
                                )}
                        </div>

                        <div
                            className={styles.presetRow}
                            role="group"
                            aria-label="Hazır test örnekleri"
                        >
                            <button
                                type="button"
                                className={styles.presetButton}
                                disabled={!enabled}
                                onClick={() =>
                                    applyQuickCase(QUICK_TEST_CASES.exact)
                                }
                            >
                                Doğru örnek
                            </button>
                            <button
                                type="button"
                                className={styles.presetButton}
                                disabled={!enabled}
                                onClick={() =>
                                    applyQuickCase(QUICK_TEST_CASES.decimalSwap)
                                }
                            >
                                Ondalık hatası
                            </button>
                            <button
                                type="button"
                                className={styles.presetButton}
                                disabled={!enabled}
                                onClick={() =>
                                    applyQuickCase(QUICK_TEST_CASES.rowShift)
                                }
                            >
                                1 satır kayma
                            </button>
                            <button
                                type="button"
                                className={styles.presetButton}
                                disabled={!enabled}
                                onClick={() =>
                                    applyQuickCase(
                                        QUICK_TEST_CASES.scaling1000x,
                                    )
                                }
                            >
                                1.000× birim hatası
                            </button>
                            <button
                                type="button"
                                className={styles.presetButton}
                                disabled={!enabled}
                                onClick={() =>
                                    applyQuickCase(QUICK_TEST_CASES.rounding01)
                                }
                            >
                                0,1 MWh yuvarlama
                            </button>
                            {pastedText.length > 0 && (
                                <button
                                    type="button"
                                    className={styles.presetButton}
                                    disabled={!enabled}
                                    onClick={() => applyQuickCase("")}
                                >
                                    Temizle
                                </button>
                            )}
                        </div>

                        {showLocalePrompt && (
                            <div
                                className={styles.localePrompt}
                                data-testid="locale-confirmation"
                            >
                                <p className={styles.localePromptText}>
                                    {validation.ambiguousExample
                                        ? validation.ambiguousExample.raw.includes(
                                              ",",
                                          )
                                            ? `Biçim belirsiz: ${validation.ambiguousExample.clock} satırındaki «${validation.ambiguousExample.raw}» değeri Türkçe Excel'de ondalık ayıracı, İngilizce Excel'de binlik ayıracı olabilir. Kullandığınız Excel yerel ayarını seçin:`
                                            : `Biçim belirsiz: ${validation.ambiguousExample.clock} satırındaki «${validation.ambiguousExample.raw}» değeri Türkçe Excel'de binlik ayıracı, İngilizce Excel'de ondalık ayıracı olabilir. Kullandığınız Excel yerel ayarını seçin:`
                                        : "Excel yerel ayarınızı değiştirerek sonucu yeniden kontrol edin:"}
                                </p>
                                <div
                                    className={styles.localeButtons}
                                    role="group"
                                    aria-label="Excel yerel ayar seçimi"
                                >
                                    <button
                                        type="button"
                                        className={styles.localeButton}
                                        aria-pressed={localeChoice === "tr"}
                                        onClick={() => setLocaleChoice("tr")}
                                    >
                                        Türkçe Excel (nokta = binlik, virgül =
                                        ondalık)
                                    </button>
                                    <button
                                        type="button"
                                        className={styles.localeButton}
                                        aria-pressed={localeChoice === "en"}
                                        onClick={() => setLocaleChoice("en")}
                                    >
                                        İngilizce Excel (nokta = ondalık, virgül
                                        = binlik)
                                    </button>
                                </div>
                            </div>
                        )}

                        {validation.diffs.length > 0 && (
                            <div
                                className={styles.diffWrap}
                                data-testid="paste-diff-table"
                            >
                                <table className={styles.diffTable}>
                                    <thead>
                                        <tr>
                                            <th scope="col">Saat</th>
                                            <th scope="col">Beklenen (MWh)</th>
                                            <th scope="col">Yapıştırılan</th>
                                            <th scope="col">Bulgu</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {validation.diffs.map((diff) => (
                                            <tr key={diff.hour}>
                                                <th scope="row">
                                                    {diff.clock}
                                                </th>
                                                <td>{diff.expectedTr}</td>
                                                <td>{diff.pastedRaw}</td>
                                                <td>{diff.note}</td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>

                    <div className={styles.cardFooter}>
                        <a className={styles.nextStep} href={kgupGuidePath}>
                            Üretim planı (KGÜP) saatleri açık mı? →
                        </a>
                        <button
                            type="button"
                            className={styles.shareButton}
                            disabled={!enabled}
                            onClick={() => {
                                void handleShareCleanUrl();
                            }}
                        >
                            Bağlantıyı kopyala
                        </button>
                    </div>
                </div>
            </div>

            <div className={styles.previewColumn}>
                <div className={styles.card}>
                    <div className={styles.cardHeader}>
                        <h2
                            className={styles.cardTitle}
                            data-testid="sample-card-heading"
                        >
                            <span className={styles.titleGroup}>
                                {SAMPLE_PLANT.plantName}
                            </span>{" "}
                            <span className={styles.titleGroup}>
                                {`·\u00a0${SAMPLE_PLANT.dateLabelTr}`}
                            </span>
                        </h2>
                        <span className={styles.metaPill}>
                            {SAMPLE_PLANT.capacityDcMw} MWp panel /{" "}
                            {SAMPLE_PLANT.capacityAcMw} MW AC · Türkiye saati ·
                            MWh
                        </span>
                    </div>

                    <div className={styles.tableWrap}>
                        <table
                            className={styles.table}
                            data-testid="sample-forecast-table"
                        >
                            <caption id="sample-table-caption">
                                <span className={styles.titleGroup}>
                                    Örnek santral
                                </span>{" "}
                                <span className={styles.titleGroup}>
                                    {"·\u00a0Türkiye saati"}
                                </span>{" "}
                                <span className={styles.titleGroup}>
                                    {"·\u00a0Saat başlangıcı"}
                                </span>{" "}
                                <span className={styles.titleGroup}>
                                    {"·\u00a0MWh (00:00–23:00)"}
                                </span>
                            </caption>
                            <thead>
                                <tr>
                                    <th scope="col">Saat</th>
                                    <th scope="col">Tahmin (MWh)</th>
                                    <th scope="col">Saatlik dağılım</th>
                                </tr>
                            </thead>
                            <tbody>
                                {SAMPLE_HOURS.map((row) => {
                                    const widthPercent =
                                        SAMPLE_PLANT.peakMwh > 0 &&
                                        row.energyMwh !== null
                                            ? Math.round(
                                                  (row.energyMwh /
                                                      SAMPLE_PLANT.peakMwh) *
                                                      100,
                                              )
                                            : 0;
                                    const rowState = diffByHour.get(row.hour);
                                    return (
                                        <tr
                                            key={row.hour}
                                            data-hour={row.hour}
                                            data-sunlit={row.sunlit}
                                            data-row-state={rowState}
                                        >
                                            <th scope="row">{row.clock}</th>
                                            <td>{row.formattedTr}</td>
                                            <td className={styles.barCell}>
                                                <span
                                                    className={styles.barTrack}
                                                    aria-hidden="true"
                                                >
                                                    <span
                                                        className={
                                                            styles.barFill
                                                        }
                                                        style={{
                                                            width: `${widthPercent}%`,
                                                        }}
                                                    />
                                                </span>
                                            </td>
                                        </tr>
                                    );
                                })}
                            </tbody>
                            <tfoot>
                                <tr>
                                    <th scope="row">Günlük toplam</th>
                                    <td>
                                        {SAMPLE_PLANT.dailyTotalLabelTr} MWh
                                    </td>
                                    <td />
                                </tr>
                            </tfoot>
                        </table>
                    </div>

                    <p className={styles.caveat} data-testid="synthetic-caveat">
                        {SAMPLE_CAVEAT}
                    </p>
                </div>
            </div>
        </section>
    );
}
