"use client";

import { useState } from "react";
import { money, energyPrice } from "@/lib/content/figures";
import {
    defaultImbalanceHour,
    imbalanceOfHour,
    type ImbalanceRules,
} from "@/lib/imbalance";
import { kupstOfHour, type KupstRules } from "@/lib/kupst";
import { readNumber } from "@/features/public-site/number-input";
import { clock } from "../gates";
import { DragRange } from "../drag-range";
import { dayMinutes } from "./schedule";

function quantity(text: string) {
    const read = readNumber(text);
    return "value" in read && read.value >= 0 ? read.value : null;
}

export function Fault({
    plant,
    portfolio,
    hours,
    from,
}: {
    plant: number;
    portfolio: number;
    hours: number;
    from: string;
}) {
    const [at, setAt] = useState("10:15");
    const [mw, setMw] = useState("35");
    const [scope, setScope] = useState("plant");
    const amount = quantity(mw);
    const [h, m] = at.split(":").map(Number);
    const due = (h! + hours) * 60 + m!;
    const threshold = scope === "plant" ? plant : portfolio;
    return (
        <div>
            <h3>Arıza kaçta DBP'de olmalı?</h3>
            <p>
                {from} itibarıyla · <a href="#dbp">Kimler açıklama yapar?</a>
            </p>
            <noscript>
                Örnek · {at}, tesiste {mw} MW
            </noscript>
            <div className="kgup-inputs">
                <label>
                    Arıza saati
                    <input
                        type="time"
                        value={at}
                        onChange={(e) => setAt(e.target.value)}
                    />
                </label>
                <label>
                    Güç kaybı (MW)
                    <input
                        inputMode="decimal"
                        value={mw}
                        onChange={(e) => setMw(e.target.value)}
                    />
                </label>
                <label>
                    Kapsam
                    <select
                        value={scope}
                        onChange={(e) => setScope(e.target.value)}
                    >
                        <option value="plant">Tesis</option>
                        <option value="portfolio">Portföy</option>
                    </select>
                </label>
            </div>
            <div aria-live="polite">
                {!at || amount === null ? (
                    "Arıza saatini ve güç kaybını girin."
                ) : (
                    <>
                        {amount >= threshold
                            ? threshold + " MW ve üzeri: açıklayın."
                            : threshold +
                              " MW altında: yalnız dâhilî bilgiyse açıklayın. YEK-G tesisinde güç eşiği aranmaz."}{" "}
                        <strong>
                            Son saat {due >= dayMinutes ? "ertesi gün " : ""}
                            {clock(due)}
                        </strong>
                    </>
                )}
            </div>
            <p>
                Toplayıcıdaysanız bu süreyi beklemeyin: arızayı derhâl
                toplayıcınıza bildirin, açıklamayı o yapar.
            </p>
        </div>
    );
}

export function Late({
    imbalance,
    kupst,
    sale,
    plan,
}: {
    imbalance: ImbalanceRules;
    kupst: KupstRules;
    sale: number;
    plan: number;
}) {
    const sample = defaultImbalanceHour;
    const [sold, setSold] = useState(String(sample.soldMwh));
    const [actual, setActual] = useState(String(sample.producedMwh));
    const [elapsed, setElapsed] = useState(sale + 1);
    const planned = quantity(sold);
    const produced = quantity(actual);
    const before = sale * 2 - elapsed;
    const hour = {
        ...sample,
        soldMwh: planned ?? 0,
        producedMwh: produced ?? 0,
    };
    const loss = imbalanceOfHour(hour, imbalance).netLoss;
    const charge = kupstOfHour(
        { ...hour, planMwh: hour.soldMwh },
        kupst,
    ).amount;
    const total = (before <= sale ? loss : 0) + (before <= plan ? charge : 0);
    return (
        <div>
            <h3>Farkı geç görmek ne tutar?</h3>
            <p>
                10 Aralık 2026, 12:00 gerçek fiyatları · Lisanslı, grup dışı
                GES. Sistem açıkta. PTF {energyPrice(sample.dayAheadPrice)}, SMF{" "}
                {energyPrice(sample.systemMarginalPrice)}.
            </p>
            <div className="kgup-inputs">
                <label>
                    Satış ve plan (MWh)
                    <input
                        inputMode="decimal"
                        value={sold}
                        onChange={(e) => setSold(e.target.value)}
                    />
                </label>
                <label>
                    Üretim (MWh)
                    <input
                        inputMode="decimal"
                        value={actual}
                        onChange={(e) => setActual(e.target.value)}
                    />
                </label>
            </div>
            <noscript>
                Satış ve plan {sold} MWh, üretim {actual} MWh
            </noscript>
            {planned === null || produced === null ? (
                <p>İki miktarı da sıfır veya üzerinde girin.</p>
            ) : (
                <>
                    <div className="kgup-loss">
                        <div
                            style={{
                                left: "50%",
                                height:
                                    (100 * loss) / (loss + charge || 1) + "%",
                            }}
                        />
                        <div
                            className="kgup-plan"
                            style={{
                                left: 100 * (1 - plan / (2 * sale)) + "%",
                                height:
                                    (100 * charge) / (loss + charge || 1) + "%",
                            }}
                        />
                        <i
                            style={{ left: (100 * elapsed) / (sale * 2) + "%" }}
                        />
                        <DragRange
                            label="Farkı gördüğünüz an"
                            min={0}
                            max={sale * 2}
                            value={elapsed}
                            valueText={before + " dk kala"}
                            onChange={setElapsed}
                        />
                    </div>
                    <small>Teslime kalan süre</small>
                    <div className="kgup-scale">
                        <span>{sale * 2} dk</span>
                        <span>{sale} · Satış</span>
                        <span>{plan} · Plan</span>
                    </div>
                    <div aria-live="polite">
                        {before} dk kala <strong>{money(total)}</strong>
                        <small>
                            Dengesizlik {money(before <= sale ? loss : 0)} ·
                            KÜPST {money(before <= plan ? charge : 0)}
                        </small>
                    </div>
                </>
            )}
            <p>
                Açıkken satışın ve planın üretime eşitlendiği varsayılır. GİP
                işlem maliyeti hariçtir.
            </p>
        </div>
    );
}
