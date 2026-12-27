import { useState } from "react";
import { energy } from "@/lib/content/figures";
import { imbalanceOfHour } from "@/lib/imbalance";
import { kupstOfHour } from "@/lib/kupst";
import { ClockDigits } from "../clock-digits";
import { DragRange } from "../drag-range";
import { linearScale } from "../drawing";
import {
    clock,
    hourSpan,
    planState,
    saleState,
    timeLeft,
    type gatesOf,
} from "../gates";
import { tl, type Result } from "./model";
import css from "./page.module.css";

export function Correction({
    result,
    gates,
    hour,
}: {
    result: Result;
    gates: NonNullable<ReturnType<typeof gatesOf>>;
    hour: number;
}) {
    const [before, setBefore] = useState(80);
    const [frozen, freeze] = useState(false);
    const end = hour * 60;
    const start = end - 120;
    const at = end - before;
    const sale = saleState(gates, at, hour);
    const plan = planState(gates, at, hour, frozen);
    const position = linearScale([start, end], [0, 100]);
    const { settlement: s, charge, ku } = result;
    const balanced = imbalanceOfHour(
        { ...s, soldMwh: s.producedMwh },
        result.im,
    );
    const adjusted =
        ku && kupstOfHour({ ...result.hour, planMwh: s.producedMwh }, ku);
    const options = [
        { label: "Değişiklik yok", im: s, ku: charge, open: true },
        { label: "Yalnız GİP", im: balanced, ku: charge, open: sale.open },
        { label: "Yalnız KGÜP", im: s, ku: adjusted, open: plan.open },
        {
            label: "Her ikisi",
            im: balanced,
            ku: adjusted,
            open: sale.open && plan.open,
        },
    ];
    return (
        <section>
            <h3>{hourSpan(hour)} için neyi düzeltebilirsiniz?</h3>
            <div className={css.timeline}>
                <div
                    style={{ width: position(end - gates.intradayGate) + "%" }}
                >
                    GİP · {clock(end - gates.intradayGate)}
                </div>
                <div style={{ width: position(end - gates.planGate) + "%" }}>
                    KGÜP · {clock(end - gates.planGate)}
                </div>
                <i style={{ left: position(at) + "%" }} />
                <DragRange
                    label="Düzeltme saati"
                    min={start}
                    max={end}
                    value={at}
                    valueText={clock(at)}
                    onChange={(v) => setBefore(end - v)}
                />
            </div>
            <div className={css.settings}>
                <ClockDigits value={clock(at)} />
                <span>
                    {sale.open
                        ? `GİP için ${timeLeft(before - gates.intradayGate)} kaldı.`
                        : "GİP kapandı."}{" "}
                    {plan.open
                        ? `KGÜP için ${timeLeft(before - gates.planGate)} kaldı.`
                        : plan.step === "frozen"
                          ? "KGÜP kilitli."
                          : "KGÜP kapandı."}
                </span>
                <label>
                    <input
                        type="checkbox"
                        checked={frozen}
                        onChange={(e) => freeze(e.target.checked)}
                    />{" "}
                    KGÜP kilitli
                </label>
            </div>
            <div className={css.options}>
                {options.map((o) => (
                    <div key={o.label} data-open={o.open}>
                        <strong>{o.label}</strong>
                        {o.open ? (
                            <>
                                <span>
                                    Dengesizlik <b>{tl(o.im.netLoss)}</b>
                                </span>
                                <span>
                                    KÜPST <b>{o.ku ? tl(o.ku.amount) : "—"}</b>
                                </span>
                            </>
                        ) : (
                            <span>Kapalı</span>
                        )}
                    </div>
                ))}
            </div>
            <p>
                GİP işlemi {energy(s.absImbalanceMwh)}{" "}
                {s.kind === "positive" ? "satış" : "alış"}, yeni plan{" "}
                {energy(s.producedMwh)}. İşlem bedeli hariçtir. SMF işlem
                sırasında henüz belli olmaz.
            </p>
        </section>
    );
}
