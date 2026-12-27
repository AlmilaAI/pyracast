import "./kgup.css";
import { formatDay } from "@/lib/format/time";
import { imbalanceRules } from "@/lib/imbalance";
import { kupstRules } from "@/lib/kupst";
import { gateRuleIds, ruleOnOrAfter, selectRules } from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import { gatesOf } from "../gates";
import { Board } from "./board";
import { Fault, Late } from "./checks";

const example = "2026-12-10";

export default function Instrument({
    day,
    ruleData: { rules },
}: InstrumentProps) {
    const gates = gatesOf(rules, example);
    const imbalance = imbalanceRules(rules, "deficit", example);
    const kupst = kupstRules(rules, "licensed", false, example);
    const window = ruleOnOrAfter(rules, "dbp.reportWindow", day);
    const plant = ruleOnOrAfter(rules, "dbp.plantThreshold", day);
    const portfolio = ruleOnOrAfter(rules, "dbp.portfolioThreshold", day);
    return (
        <div className="kgup">
            <div className="kgup-instrument">
                <Board
                    initial={Math.floor(new Date().getTime() / 60000)}
                    rules={selectRules(rules, [
                        ...Object.values(gateRuleIds),
                        "market.dayAheadMaxDelay",
                    ])}
                />
                <div className="kgup-checks" data-nosnippet="">
                    {gates && imbalance && kupst && (
                        <Late
                            imbalance={imbalance}
                            kupst={kupst}
                            sale={gates.intradayGate}
                            plan={gates.planGate}
                        />
                    )}
                    {window && plant && portfolio && (
                        <Fault
                            from={formatDay("tr", window.validFrom)}
                            plant={plant.value}
                            portfolio={portfolio.value}
                            hours={window.value}
                        />
                    )}
                </div>
            </div>
        </div>
    );
}
