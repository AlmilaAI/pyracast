import type { MarketRuleBook } from "@/lib/market-rules";
import { gateRuleIds, ruleOn } from "@/lib/market-rules";
import { shiftDay } from "@/lib/format/time";
import { StepRows } from "../step-rows";
import { clock, timeLeft } from "../gates";
import { stepsOf, type Reading } from "./schedule";

export function Steps({
    reading,
    rules,
}: {
    reading: Reading;
    rules: MarketRuleBook;
}) {
    const { day, at, frozen } = reading;
    const { events, next } = stepsOf(reading);
    return (
        <details className="kgup-steps">
            <summary>
                Tüm saatler ve dayanakları
                {next && (
                    <small>
                        {next[2]} · {clock(next[1])} · {timeLeft(next[1] - at)}{" "}
                        kaldı
                    </small>
                )}
            </summary>
            <StepRows
                label="Türkiye saatiyle piyasa adımları"
                rows={events.map(([id, minute, step, system]) => {
                    const rule = ruleOn(
                        rules,
                        gateRuleIds[id],
                        id === "intradayGate" || id === "updateAfter"
                            ? day
                            : shiftDay(day, -1),
                    )!;
                    const article = rule.sourceId.startsWith("epias")
                        ? rule.also?.[0]
                        : rule;
                    return {
                        id,
                        step: (
                            <>
                                {step}
                                <small>{system}</small>
                            </>
                        ),
                        value: (
                            <>
                                {id === "updateAfter" && frozen
                                    ? "Kilitli"
                                    : clock(minute)}
                                <small>
                                    {minute < 0 ? "Önceki gün" : "Teslim günü"}
                                </small>
                                {minute === next?.[1] && (
                                    <b>{timeLeft(minute - at)} kaldı</b>
                                )}
                            </>
                        ),
                        article,
                    };
                })}
            />
        </details>
    );
}
