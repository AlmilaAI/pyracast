"use client";

import { useState, useSyncExternalStore, type CSSProperties } from "react";
import { DragRange } from "../drag-range";
import { ClippingChart } from "./clipping-chart";
import { MarketChart } from "./market-chart";
import {
    CLOUD_DEPTH_MAX,
    CLOUD_DEPTH_MIN,
    CLOUD_DEPTH_STEP,
    CLOUD_HOUR_MAX,
    CLOUD_HOUR_MIN,
    CLOUD_HOUR_STEP,
    DC_AC_RATIOS,
    DEFAULT_CLOUD_DEPTH,
    DEFAULT_CLOUD_HOUR,
    DEFAULT_DC_AC_RATIO,
    DEFAULT_PRESET_ID,
    DEFAULT_PRODUCED_MWH,
    MARKET_PRESETS,
    PLAN_SOLD_MWH,
    PRODUCED_BUTTON_STEP,
    PRODUCED_MAX_MWH,
    PRODUCED_MIN_MWH,
    PRODUCED_QUICK_MWH,
    computeBaselineDeltas,
    createSnapshot,
    evaluateClipping,
    evaluateMarketComparison,
    formatHalfHour,
    formatLostEnergy,
    formatMw,
    formatMwh,
    formatMwhOne,
    formatRatio,
    formatSignedMw,
    formatSignedMwh,
    formatSignedTl,
    formatTl,
    type BaselineDeltas,
    type ClippingEvaluation,
    type DcAcRatio,
    type MarketComparisonEvaluation,
    type MarketPresetId,
    type MarketTable,
    type PinnedSnapshot,
} from "./model";
import styles from "./page.module.css";

const noopSubscribe = () => () => {};

function useHydrated(): boolean {
    return useSyncExternalStore(
        noopSubscribe,
        () => true,
        () => false,
    );
}

function clamp(value: number, min: number, max: number): number {
    return Math.max(min, Math.min(max, value));
}

function roundTenth(value: number): number {
    return Math.round(value * 10) / 10;
}

function signTag(value: number): "up" | "down" | "zero" {
    return value > 0 ? "up" : value < 0 ? "down" : "zero";
}

function SliderControl({
    title,
    readout,
    label,
    name,
    min,
    max,
    step,
    buttonStep,
    value,
    valueText,
    decLabel,
    incLabel,
    hydrated,
    emphasis = "default",
    onChange,
}: {
    title: string;
    readout: string;
    label: string;
    name: string;
    min: number;
    max: number;
    step: number;
    buttonStep: number;
    value: number;
    valueText: string;
    decLabel: string;
    incLabel: string;
    hydrated: boolean;
    emphasis?: "default" | "forest";
    onChange: (next: number) => void;
}) {
    const share = max > min ? (value - min) / (max - min) : 0;
    return (
        <div className={styles.sliderBox}>
            <div className={styles.sliderHead}>
                <span className={styles.sliderTitle}>{title}</span>
                <span className={styles.sliderValue}>{readout}</span>
            </div>
            <div className={styles.sliderRow}>
                <button
                    type="button"
                    className={styles.stepper}
                    aria-label={decLabel}
                    disabled={!hydrated || value <= min}
                    onClick={() =>
                        onChange(
                            roundTenth(clamp(value - buttonStep, min, max)),
                        )
                    }
                >
                    −
                </button>
                <div className={styles.trackWrap}>
                    <div className={styles.trackRail} aria-hidden="true">
                        <div
                            className={styles.trackFill}
                            data-tone={emphasis}
                            style={{ "--share": share } as CSSProperties}
                        />
                    </div>
                    <DragRange
                        label={label}
                        name={name}
                        min={min}
                        max={max}
                        step={step}
                        value={value}
                        valueText={valueText}
                        disabled={!hydrated}
                        onChange={onChange}
                    />
                    <span
                        className={styles.trackThumb}
                        data-tone={emphasis}
                        style={{ "--share": share } as CSSProperties}
                        aria-hidden="true"
                    />
                </div>
                <button
                    type="button"
                    className={styles.stepper}
                    aria-label={incLabel}
                    disabled={!hydrated || value >= max}
                    onClick={() =>
                        onChange(
                            roundTenth(clamp(value + buttonStep, min, max)),
                        )
                    }
                >
                    +
                </button>
            </div>
        </div>
    );
}

function PinnedBaselineStrip({
    hydrated,
    pinned,
    deltas,
    onTogglePin,
}: {
    hydrated: boolean;
    pinned: PinnedSnapshot | null;
    deltas: BaselineDeltas | null;
    onTogglePin: () => void;
}) {
    return (
        <section
            className={styles.pinStrip}
            aria-labelledby="pin-strip-heading"
            data-pinned={pinned ? "true" : "false"}
            data-testid="pin-strip"
        >
            <div className={styles.pinHeader}>
                <div>
                    <h2 id="pin-strip-heading" className={styles.pinTitle}>
                        Referans karşılaştırması
                    </h2>
                    <p
                        className={styles.pinCaption}
                        data-testid="pin-reference-label"
                    >
                        {pinned
                            ? `Sabitlenen durum: ${pinned.label}`
                            : "Mevcut A ve B ayarlarını kilitleyip diğer senaryolarla anlık farkı görün."}
                    </p>
                </div>
                <button
                    type="button"
                    className={styles.pinButton}
                    disabled={!hydrated}
                    aria-pressed={pinned !== null}
                    data-testid="pin-baseline-button"
                    onClick={onTogglePin}
                >
                    {pinned ? "Sabitlemeyi kaldır" : "Bu durumu sabitle"}
                </button>
            </div>

            {deltas && (
                <div className={styles.deltaGrid} data-testid="delta-grid">
                    <div className={styles.deltaCell}>
                        <span>Kayıp AC enerji</span>
                        <output
                            aria-label="Kayıp AC enerji farkı"
                            data-testid="delta-lost-mwh"
                            data-sign={signTag(deltas.lostAcEnergyMwh)}
                        >
                            {formatSignedMwh(deltas.lostAcEnergyMwh)}
                        </output>
                    </div>
                    <div className={styles.deltaCell}>
                        <span>Emilen tepe güç</span>
                        <output
                            aria-label="Emilen tepe güç farkı"
                            data-testid="delta-absorbed-mw"
                        >
                            {formatSignedMw(deltas.peakAbsorbedMw)}
                        </output>
                    </div>
                    {deltas.kupstAmount !== null && (
                        <div className={styles.deltaCell}>
                            <span>KÜPST</span>
                            <output
                                aria-label="KÜPST farkı"
                                data-testid="delta-kupst"
                            >
                                {formatSignedTl(deltas.kupstAmount)}
                            </output>
                        </div>
                    )}
                    {deltas.imbalanceLoss !== null && (
                        <div className={styles.deltaCell}>
                            <span>Dengesizlik net kaybı</span>
                            <output
                                aria-label="Dengesizlik farkı"
                                data-testid="delta-imbalance"
                            >
                                {formatSignedTl(deltas.imbalanceLoss)}
                            </output>
                        </div>
                    )}
                    {deltas.totalNetLossTl !== null && (
                        <div className={styles.deltaCell}>
                            <span>PTF&apos;ye göre toplam kayıp</span>
                            <output
                                aria-label="Toplam net kayıp farkı"
                                data-testid="delta-total"
                                data-sign={signTag(deltas.totalNetLossTl)}
                            >
                                {formatSignedTl(deltas.totalNetLossTl)}
                            </output>
                        </div>
                    )}
                </div>
            )}
        </section>
    );
}

function StageASection({
    hydrated,
    dcAcRatio,
    cloudDepth,
    cloudHour,
    evalState,
    deltas,
    onRatioChange,
    onDepthChange,
    onHourChange,
}: {
    hydrated: boolean;
    dcAcRatio: DcAcRatio;
    cloudDepth: number;
    cloudHour: number;
    evalState: ClippingEvaluation;
    deltas: BaselineDeltas | null;
    onRatioChange: (ratio: DcAcRatio) => void;
    onDepthChange: (depth: number) => void;
    onHourChange: (hour: number) => void;
}) {
    return (
        <section
            id="kirpma-bulut"
            className={styles.card}
            aria-labelledby="stage-a-heading"
        >
            <div className={styles.cardHead}>
                <div>
                    <h2 id="stage-a-heading">
                        A · Yüksek DC/AC oranı bulutu nasıl emer?
                    </h2>
                    <p>
                        Santral düzeyi DC/AC oranını seçip bulutun derinliğini
                        ve geçiş saatini sürükleyin. Kırpılan tepe güç (MW) ile
                        gerçekte kaybolan AC enerjiyi (MWh) ayrı ayrı izleyin.
                    </p>
                </div>
                <p
                    className={styles.disclaimerBadge}
                    data-testid="synthetic-disclaimer"
                >
                    Örnek sentetik santral (10 MW AC) — kendi santralinizde
                    oranlar farklı olabilir
                </p>
            </div>

            <div className={styles.ratioBlock}>
                <span className={styles.ratioTitle}>
                    {`DC/AC oranı — santral düzeyi (tekil inverter kırpması modellenmez) · seçili: ${formatRatio(dcAcRatio)}`}
                </span>
                <div
                    className={styles.pillRow}
                    role="group"
                    aria-label="Santral düzeyi DC/AC oranı"
                >
                    {DC_AC_RATIOS.map((ratio) => (
                        <button
                            key={ratio}
                            type="button"
                            className={styles.pill}
                            disabled={!hydrated}
                            aria-pressed={dcAcRatio === ratio}
                            data-testid={`dc-ac-${ratio.toFixed(1).replace(".", "-")}`}
                            onClick={() => onRatioChange(ratio)}
                        >
                            {`DC/AC ${formatRatio(ratio)}`}
                        </button>
                    ))}
                </div>
            </div>

            <div
                className={styles.statusBanner}
                data-tone={evalState.fullyAbsorbed ? "absorbed" : "loss"}
                data-testid="clipping-verdict"
            >
                {evalState.fullyAbsorbed
                    ? `Kırpma rezervi %${cloudDepth} bulutu tamamen emdi — AC çıkışta 0,00 MWh kayıp`
                    : cloudDepth === 0
                      ? "Bulut yok — santral açık gökyüzü AC eğrisini izliyor"
                      : `Bulut AC sınırının altına indi — ${formatLostEnergy(evalState)} AC enerji kaybı`}
            </div>

            <ClippingChart evalState={evalState} />

            <div className={styles.sliderGrid}>
                <SliderControl
                    title="Bulut derinliği"
                    readout={`%${cloudDepth}`}
                    label="Bulut derinliği yüzde"
                    name="cloud-depth"
                    min={CLOUD_DEPTH_MIN}
                    max={CLOUD_DEPTH_MAX}
                    step={1}
                    buttonStep={CLOUD_DEPTH_STEP}
                    value={cloudDepth}
                    valueText={`Yüzde ${cloudDepth} bulut`}
                    decLabel="Bulut derinliğini yüzde 5 azalt"
                    incLabel="Bulut derinliğini yüzde 5 artır"
                    hydrated={hydrated}
                    emphasis="forest"
                    onChange={onDepthChange}
                />
                <SliderControl
                    title="Bulut geçiş saati"
                    readout={formatHalfHour(cloudHour)}
                    label="Bulut geçiş saati"
                    name="cloud-hour"
                    min={CLOUD_HOUR_MIN}
                    max={CLOUD_HOUR_MAX}
                    step={CLOUD_HOUR_STEP}
                    buttonStep={CLOUD_HOUR_STEP}
                    value={cloudHour}
                    valueText={`Saat ${formatHalfHour(cloudHour)}`}
                    decLabel="Bulut saatini 30 dakika geri al"
                    incLabel="Bulut saatini 30 dakika ileri al"
                    hydrated={hydrated}
                    onChange={onHourChange}
                />
            </div>

            <div className={styles.metrics}>
                <div className={styles.metric}>
                    <span>Tepe kırpılan güç (açık gökyüzü)</span>
                    <output
                        aria-label="Tepe kırpılan güç"
                        data-testid="peak-clipped-mw"
                    >
                        {formatMw(evalState.peakClippedMw)}
                    </output>
                    <small>
                        10 MW AC sınırının üzerindeki santral düzeyi DC tavanı
                    </small>
                </div>

                <div className={styles.metric} data-emphasis="absorbed">
                    <span>Kırpmanın emdiği tepe güç</span>
                    <output
                        aria-label="Kırpmanın emdiği tepe güç"
                        data-testid="peak-absorbed-mw"
                    >
                        {formatMw(evalState.peakAbsorbedMw)}
                    </output>
                    <small>
                        Bulut düşüşünün sayaçta hissedilmeden emilen MW bölümü
                    </small>
                </div>

                <div
                    className={styles.metric}
                    data-emphasis={
                        evalState.lostAcEnergyMwh > 0 ||
                        evalState.hasSubHundredthLoss
                            ? "loss"
                            : "absorbed"
                    }
                >
                    <span>Kayıp AC enerji</span>
                    <output
                        aria-label="Kayıp AC enerji"
                        data-testid="lost-ac-energy"
                    >
                        {formatLostEnergy(evalState)}
                    </output>
                    {deltas && (
                        <span
                            className={styles.inlineDelta}
                            data-sign={signTag(deltas.lostAcEnergyMwh)}
                            data-testid="inline-delta-lost-mwh"
                        >
                            {`Sabite göre ${formatSignedMwh(deltas.lostAcEnergyMwh)}`}
                        </span>
                    )}
                    <small>
                        {`Gün içi AC üretiminin %${evalState.lostAcSharePct.toFixed(1).replace(".", ",")} kadarı (teslim: ${formatMwh(evalState.deliveredAcEnergyMwh)})`}
                    </small>
                </div>

                <div className={styles.metric}>
                    <span>Bulut merkezinde AC çıkış</span>
                    <output
                        aria-label="Bulut merkezinde AC çıkış"
                        data-testid="center-ac-mw"
                    >
                        {formatMw(evalState.acAtCloudCenterMw)}
                    </output>
                    <small>
                        {`Saat ${formatHalfHour(cloudHour)} bulut sonrası DC: ${formatMw(evalState.dcCloudAtCenterMw)}`}
                    </small>
                </div>
            </div>
        </section>
    );
}

function StageBSection({
    hydrated,
    presetId,
    producedMwh,
    evalState,
    deltas,
    missingNotice,
    onPresetChange,
    onProducedChange,
}: {
    hydrated: boolean;
    presetId: MarketPresetId;
    producedMwh: number;
    evalState: MarketComparisonEvaluation | null;
    deltas: BaselineDeltas | null;
    missingNotice: string;
    onPresetChange: (id: MarketPresetId) => void;
    onProducedChange: (mwh: number) => void;
}) {
    if (!evalState) {
        return (
            <section
                id="kupst-dengesizlik"
                className={styles.card}
                aria-labelledby="stage-b-heading"
            >
                <div className={styles.cardHead}>
                    <h2 id="stage-b-heading">
                        B · KÜPST mü pahalı, dengesizlik mi?
                    </h2>
                    <p data-testid="missing-rules-notice">{missingNotice}</p>
                </div>
            </section>
        );
    }

    const { preset } = evalState;
    const epiasAction =
        evalState.imbalanceEpiasDirection === "takes"
            ? "EPİAŞ keser"
            : evalState.imbalanceEpiasDirection === "pays"
              ? "EPİAŞ öder"
              : "Satışla üretim eşit";

    const verdictText =
        evalState.largerBill === "kupst"
            ? evalState.kupstFloorActive
                ? `KÜPST daha pahalı (${evalState.ratioLabel}) — 750 TL/MWh taban fiyatı devrede`
                : `KÜPST daha pahalı (${evalState.ratioLabel}) — piyasa fiyatıyla hesaplandı (taban devre dışı)`
            : evalState.largerBill === "imbalance"
              ? evalState.kupstAmount === 0
                  ? "Dengesizlik daha pahalı — yalnızca dengesizlik (KÜPST tolerans içinde)"
                  : `Dengesizlik daha pahalı (${evalState.ratioLabel})`
              : evalState.largerBill === "equal"
                ? "KÜPST ve dengesizlik net kaybı bu saatte eşit"
                : "10,0 MWh hedefi tuttu — KÜPST ve dengesizlik sıfır";

    return (
        <section
            id="kupst-dengesizlik"
            className={styles.card}
            aria-labelledby="stage-b-heading"
        >
            <div className={styles.cardHead}>
                <div>
                    <h2 id="stage-b-heading">
                        B · KÜPST mü pahalı, dengesizlik mi?
                    </h2>
                    <p>
                        A aşamasından bağımsız, 10,0 MWh planlanmış ve
                        GÖP&apos;te satılmış tek bir saatte net üretimi
                        sürükleyin (düzeltilmiş KGÜP, dengeleme grubu hariç).
                    </p>
                </div>
                <p
                    className={styles.ruleBadge}
                    data-testid="rules-assumption-badge"
                >
                    Kasım–Aralık 2026 kuralları (lisanslı GES, aylık 30&apos;dan
                    az arıza kaydı: %8 tolerans, %5 katsayı, 750 TL/MWh taban, V
                    = 100 TL)
                </p>
            </div>

            <div className={styles.presetBlock}>
                <div
                    className={styles.pillRow}
                    role="group"
                    aria-label="Örnek 2026 EPİAŞ saatleri"
                >
                    {MARKET_PRESETS.map((item) => (
                        <button
                            key={item.id}
                            type="button"
                            className={styles.pill}
                            disabled={!hydrated}
                            aria-pressed={presetId === item.id}
                            data-testid={`preset-${item.id}`}
                            onClick={() => onPresetChange(item.id)}
                        >
                            {item.label}
                        </button>
                    ))}
                </div>
                <p className={styles.presetMeta} data-testid="preset-prices">
                    {`${preset.dateLabel} · PTF ${formatTl(preset.dayAheadPrice)}/MWh · SMF ${formatTl(preset.systemMarginalPrice)}/MWh · ${preset.directionLabel} · Örnek net üretim: ${formatMwhOne(producedMwh)}`}
                </p>
            </div>

            <div
                className={styles.statusBanner}
                data-tone={
                    evalState.largerBill === "kupst"
                        ? "kupst"
                        : evalState.largerBill === "imbalance"
                          ? "imbalance"
                          : "absorbed"
                }
                data-testid="market-verdict"
            >
                {verdictText}
            </div>

            <MarketChart evalState={evalState} />

            <SliderControl
                title={`Gerçekleşen net üretim (plan ve satış: ${formatMwhOne(PLAN_SOLD_MWH)})`}
                readout={formatMwhOne(producedMwh)}
                label="Gerçekleşen saatlik üretim MWh"
                name="produced-mwh"
                min={PRODUCED_MIN_MWH}
                max={PRODUCED_MAX_MWH}
                step={0.1}
                buttonStep={PRODUCED_BUTTON_STEP}
                value={producedMwh}
                valueText={`${formatMwhOne(producedMwh)} üretim`}
                decLabel="Gerçekleşen üretimi 0,5 MWh azalt"
                incLabel="Gerçekleşen üretimi 0,5 MWh artır"
                hydrated={hydrated}
                onChange={onProducedChange}
            />

            <div
                className={styles.chipRow}
                role="group"
                aria-label="Hızlı üretim değerleri"
            >
                {PRODUCED_QUICK_MWH.map((mwh) => (
                    <button
                        key={mwh}
                        type="button"
                        className={styles.quickChip}
                        disabled={!hydrated}
                        aria-pressed={producedMwh === mwh}
                        onClick={() => onProducedChange(mwh)}
                    >
                        {Math.abs(mwh - 9.2) < 1e-6
                            ? "9,2 MWh (%8 sınır)"
                            : formatMwhOne(mwh)}
                    </button>
                ))}
            </div>

            <div className={styles.metrics}>
                <div className={styles.metric} data-emphasis="imbalance">
                    <span>Dengesizlik net kaybı</span>
                    <output
                        aria-label="Dengesizlik net kaybı"
                        data-testid="imbalance-loss"
                    >
                        {formatTl(evalState.imbalanceNetLoss)}
                    </output>
                    {deltas?.imbalanceLoss !== null &&
                        deltas?.imbalanceLoss !== undefined && (
                            <span
                                className={styles.inlineDelta}
                                data-sign={signTag(deltas.imbalanceLoss)}
                                data-testid="inline-delta-imbalance"
                            >
                                {`Sabite göre ${formatSignedTl(deltas.imbalanceLoss)}`}
                            </span>
                        )}
                    <small data-testid="imbalance-direction-note">
                        {evalState.imbalanceKind === "balanced"
                            ? epiasAction
                            : `${evalState.imbalanceKind === "negative" ? "Eksik" : "Fazla"} ${formatMwhOne(evalState.absImbalanceMwh)} · ${epiasAction} (${formatTl(evalState.imbalanceUnitPrice)}/MWh)`}
                    </small>
                </div>

                <div
                    className={styles.metric}
                    data-emphasis={
                        evalState.largerBill === "kupst" ? "kupst" : "default"
                    }
                >
                    <span>KÜPST</span>
                    <output
                        aria-label="KÜPST tutarı"
                        data-testid="kupst-amount"
                    >
                        {formatTl(evalState.kupstAmount)}
                    </output>
                    {deltas?.kupstAmount !== null &&
                        deltas?.kupstAmount !== undefined && (
                            <span
                                className={styles.inlineDelta}
                                data-sign={signTag(deltas.kupstAmount)}
                                data-testid="inline-delta-kupst"
                            >
                                {`Sabite göre ${formatSignedTl(deltas.kupstAmount)}`}
                            </span>
                        )}
                    <small>
                        {evalState.kupstBeyondToleranceMwh > 0
                            ? `Tolerans aşımı ${formatMwhOne(evalState.kupstBeyondToleranceMwh)} × ${formatTl(evalState.kupstBasePrice)} × %5`
                            : `Sapma %8 (${formatMwhOne(evalState.kupstToleranceMwh)}) tolerans içinde`}
                    </small>
                </div>

                <div className={styles.metric}>
                    <span>PTF&apos;ye göre toplam net kayıp</span>
                    <output
                        aria-label="PTF'ye göre toplam net kayıp"
                        data-testid="total-bill"
                    >
                        {formatTl(evalState.totalNetLossTl)}
                    </output>
                    {deltas?.totalNetLossTl !== null &&
                        deltas?.totalNetLossTl !== undefined && (
                            <span
                                className={styles.inlineDelta}
                                data-sign={signTag(deltas.totalNetLossTl)}
                                data-testid="inline-delta-total"
                            >
                                {`Sabite göre ${formatSignedTl(deltas.totalNetLossTl)}`}
                            </span>
                        )}
                    <small>
                        Dengesizlik net kaybı + KÜPST (nakit fatura ile fırsat
                        maliyeti toplamı)
                    </small>
                </div>

                <div className={styles.metric}>
                    <span>KÜPST baz fiyatı</span>
                    <output
                        aria-label="KÜPST baz fiyatı"
                        data-testid="kupst-base-price"
                    >
                        {`${formatTl(evalState.kupstBasePrice)}/MWh`}
                    </output>
                    <small>
                        {evalState.kupstFloorActive
                            ? "max(750 TL, PTF, SMF) → 750 TL taban devrede"
                            : "max(750 TL, PTF, SMF) → piyasa fiyatı geçerli"}
                    </small>
                </div>
            </div>

            <p className={styles.noteLine} data-testid="preset-summary">
                {preset.summary}
            </p>
            <p className={styles.noteMuted} data-testid="rules-2027-note">
                1 Ocak 2027 dengesizlik metni Resmî Gazete&apos;de düz formülle
                yayımlandı; kademeli yapının sürüp sürmeyeceği henüz
                kesinleşmedi. Bu araç yalnızca Kasım–Aralık 2026 kurallarıyla
                hesaplar.
            </p>
        </section>
    );
}

export function ClippingLabStage({
    table,
    missingNotice,
}: {
    table: MarketTable | null;
    missingNotice: string;
}) {
    const hydrated = useHydrated();
    const [dcAcRatio, setDcAcRatio] = useState<DcAcRatio>(DEFAULT_DC_AC_RATIO);
    const [cloudDepth, setCloudDepth] = useState<number>(DEFAULT_CLOUD_DEPTH);
    const [cloudHour, setCloudHour] = useState<number>(DEFAULT_CLOUD_HOUR);
    const [presetId, setPresetId] = useState<MarketPresetId>(DEFAULT_PRESET_ID);
    const [producedMwh, setProducedMwh] =
        useState<number>(DEFAULT_PRODUCED_MWH);
    const [pinned, setPinned] = useState<PinnedSnapshot | null>(null);

    const clipEval = evaluateClipping(dcAcRatio, cloudDepth, cloudHour);
    const marketEval = table
        ? evaluateMarketComparison(presetId, producedMwh, table)
        : null;
    const currentSnapshot = createSnapshot(clipEval, marketEval);
    const deltas = pinned
        ? computeBaselineDeltas(currentSnapshot, pinned)
        : null;

    return (
        <div className={styles.instrument} data-clipping-lab-instrument="">
            <PinnedBaselineStrip
                hydrated={hydrated}
                pinned={pinned}
                deltas={deltas}
                onTogglePin={() =>
                    setPinned((prev) => (prev ? null : currentSnapshot))
                }
            />

            <StageASection
                hydrated={hydrated}
                dcAcRatio={dcAcRatio}
                cloudDepth={cloudDepth}
                cloudHour={cloudHour}
                evalState={clipEval}
                deltas={deltas}
                onRatioChange={setDcAcRatio}
                onDepthChange={setCloudDepth}
                onHourChange={setCloudHour}
            />

            <StageBSection
                hydrated={hydrated}
                presetId={presetId}
                producedMwh={producedMwh}
                evalState={marketEval}
                deltas={deltas}
                missingNotice={missingNotice}
                onPresetChange={setPresetId}
                onProducedChange={setProducedMwh}
            />
        </div>
    );
}
