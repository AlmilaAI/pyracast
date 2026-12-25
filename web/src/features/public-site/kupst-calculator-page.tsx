import { marketPages, publicPath } from "@/lib/public-metadata";
import { TitledPage } from "./article-page";
import { CheckedOn } from "./checked-on";
import { kupstCalculatorRuleIds } from "./kupst";
import { KupstCalculator } from "./kupst-calculator";
import copy from "./kupst-calculator.tr.json";
import styles from "./market-page.module.css";

export function KupstCalculatorPage({ today }: { today: string }) {
    return (
        <TitledPage
            language="tr"
            page="kupstCalculator"
            title={marketPages.kupstCalculator.title}
            intro={<p>{copy.intro}</p>}
            dated={<CheckedOn rules={kupstCalculatorRuleIds} day={today} />}
        >
            <KupstCalculator today={today} />
            <div className={styles.closing}>
                <p>
                    <a href={publicPath("tr", "kupstGuide")}>
                        {marketPages.kupstGuide.title}
                    </a>
                </p>
                <p>{copy.notAdvice}</p>
            </div>
        </TitledPage>
    );
}
