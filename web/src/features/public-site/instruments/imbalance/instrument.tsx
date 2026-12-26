import { instrumentRules } from "@/lib/content/instrument-rules";
import { selectRules } from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import { Calculator } from "./calculator";
import { yearView } from "./model";

export default function Instrument({ day, ruleData }: InstrumentProps) {
    return (
        <Calculator
            day={yearView(day).initialDay}
            rules={selectRules(
                ruleData.rules,
                instrumentRules["imbalance-instrument"],
            )}
        />
    );
}
