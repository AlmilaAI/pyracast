"use client";

import { useState } from "react";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import { InlineNumber } from "../inline-number";
import kit from "../instrument.module.css";
import shared from "../stage.module.css";
import { ClippingChart } from "./clipping-chart";
import {
    CLOUD_HOUR_OPTIONS,
    DEFAULT_CLOUD_DEPTH,
    DEFAULT_CLOUD_HOUR,
    DEFAULT_DC_AC_RATIO,
    evaluateClipping,
    formatCoverageSentence,
    formatHalfHour,
    formatLostEnergy,
    formatRatio,
    parseCloudDepth,
    parseDcAcRatio,
} from "./model";
import styles from "./page.module.css";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);

export function ClippingLabStage() {
    const enabled = useClientEnabled();
    const [edited, setEdited] = useState(false);

    const [dcAcRatio, setDcAcRatio] = useState<number>(DEFAULT_DC_AC_RATIO);
    const [ratioText, setRatioText] = useState(() =>
        formatRatio(DEFAULT_DC_AC_RATIO),
    );
    const [ratioProblem, setRatioProblem] = useState<string>();

    const [cloudDepth, setCloudDepth] = useState<number>(DEFAULT_CLOUD_DEPTH);
    const [depthText, setDepthText] = useState(() =>
        String(DEFAULT_CLOUD_DEPTH),
    );
    const [depthProblem, setDepthProblem] = useState<string>();

    const [cloudHour, setCloudHour] = useState<number>(DEFAULT_CLOUD_HOUR);

    const evalState = evaluateClipping(dcAcRatio, cloudDepth, cloudHour);

    const handleRatioInput = (raw: string) => {
        setEdited(true);
        setRatioText(raw);
        const parsed = parseDcAcRatio(raw);
        if (parsed.value !== undefined) {
            setRatioProblem(undefined);
            setDcAcRatio(parsed.value);
        } else {
            setRatioProblem(parsed.problem);
        }
    };

    const handleSettleRatio = () => {
        if (!ratioProblem) setRatioText(formatRatio(evalState.dcAcRatio));
    };

    const handleDepthInput = (raw: string) => {
        setEdited(true);
        setDepthText(raw);
        const parsed = parseCloudDepth(raw);
        if (parsed.value !== undefined) {
            setDepthProblem(undefined);
            setCloudDepth(parsed.value);
        } else {
            setDepthProblem(parsed.problem);
        }
    };

    const handleDepthDrag = (nextDepth: number) => {
        setEdited(true);
        setCloudDepth(nextDepth);
        setDepthText(String(nextDepth));
        setDepthProblem(undefined);
    };

    const handleSettleDepth = () => {
        if (!depthProblem) setDepthText(String(evalState.cloudDepthPct));
    };

    const handleHourChange = (nextHour: number) => {
        setEdited(true);
        setCloudHour(nextHour);
    };

    const stale = Boolean(ratioProblem || depthProblem);

    return (
        <form
            id="kirpma-bulut"
            aria-label="DC/AC kırpma ve bulut hesaplayıcı"
            className={shared.stage}
            data-stage=""
            data-clipping-lab-instrument=""
            onSubmit={(event) => event.preventDefault()}
        >
            <div className={shared.ask}>
                <strong data-testid="state-badge">
                    {edited ? "Sizin hesabınız" : "Örnek"}
                </strong>

                <p className={shared.sentence}>
                    Panel/inverter oranı (DC/AC){" "}
                    <InlineNumber
                        name="dcAcRatio"
                        label="Panel/inverter gücü oranı (DC/AC, 1,0–2,0)"
                        value={ratioText}
                        problem={ratioProblem}
                        onChange={handleRatioInput}
                        onSettle={handleSettleRatio}
                    />
                    , saat{" "}
                    <select
                        id="clip-hour-select"
                        name="cloudHourSelect"
                        aria-label="Bulut geçiş saati"
                        className={kit.inlineSelect}
                        value={cloudHour}
                        disabled={!enabled}
                        onChange={(event) =>
                            handleHourChange(Number(event.target.value))
                        }
                    >
                        {CLOUD_HOUR_OPTIONS.map((hour) => (
                            <option key={hour} value={hour}>
                                {formatHalfHour(hour)}
                            </option>
                        ))}
                    </select>
                    ,{" "}
                    <span className={styles.inlineGroup}>
                        %
                        <InlineNumber
                            name="cloudDepth"
                            label="Bulut karartması (%)"
                            value={depthText}
                            problem={depthProblem}
                            onChange={handleDepthInput}
                            onSettle={handleSettleDepth}
                        />{" "}
                        bulut.
                    </span>
                </p>

                <div
                    className={`${shared.result} ${styles.result}`}
                    data-stale={stale}
                    id="tutar"
                >
                    <span>Sayaçta kayıp</span>
                    <output
                        className={styles.answer}
                        data-testid="lost-ac-energy"
                    >
                        {formatLostEnergy(evalState)}
                    </output>
                    <p data-testid="coverage-summary">
                        {formatCoverageSentence(evalState)}
                    </p>
                </div>

                <p className={shared.whoPays} data-testid="sample-plant-note">
                    Örnek: 10 MW inverter çıkışlı (AC) santral, açık gün.
                </p>

                <div className={styles.nextCost} data-testid="next-cost-row">
                    <p>Sayaçta kalan eksik kaça mal olur?</p>
                    <div className={styles.nextLinks}>
                        <a href={imbalancePath}>Enerji dengesizliği →</a>
                        <a href={kupstPath}>Plandan sapma bedeli (KÜPST) →</a>
                    </div>
                </div>
            </div>

            <div className={shared.picture}>
                <ClippingChart
                    evalState={evalState}
                    enabled={enabled}
                    onHourChange={handleHourChange}
                    onDepthChange={handleDepthDrag}
                />
                <p className={styles.key} aria-hidden="true">
                    <span data-look="dc">Panel gücü (DC)</span>
                    <span data-look="ac">İnverter çıkışı (AC)</span>
                    <span data-look="reserve">Kırpılan güç (rezerv)</span>
                    <span data-look="loss">Sayaçta kayıp</span>
                </p>
                <p className={`${shared.line} ${kit.controls}`}>
                    Bulutu sürükleyip saatini veya karartmasını değiştirin.
                </p>
            </div>
        </form>
    );
}
