import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { kupstCalculatorReviews } from "@/lib/content/impact";
import type { RuleData } from "@/lib/market-rules";
import { marketPages } from "@/lib/public-metadata";
import { TitledPage } from "./article-page";
import { CheckedOn, QuarantineBanner } from "./checked-on";
import { KupstCalculator } from "./kupst-calculator";
import copy from "./kupst-calculator.tr.json";
import styles from "./market-page.module.css";

export function KupstCalculatorPage({
    today,
    ruleData,
    guide,
}: {
    today: string;
    ruleData: RuleData;
    guide?: GuideArticle;
}) {
    const reviews = kupstCalculatorReviews(ruleData);
    return (
        <TitledPage
            language="tr"
            page="kupstCalculator"
            title={marketPages.kupstCalculator.title}
            intro={<p>{copy.intro}</p>}
            dated={<CheckedOn day={today} rules={ruleData.rules} />}
        >
            <QuarantineBanner reviews={reviews} />
            <KupstCalculator
                today={today}
                ruleData={ruleData}
                reviews={reviews}
            />
            <div className={styles.closing}>
                {guide && (
                    <p>
                        <a href={guide.meta.path}>
                            {withFigures(
                                guide.meta.title,
                                ruleData,
                                today,
                                articleLocalData(guide.meta),
                            )}
                        </a>
                    </p>
                )}
                <p>{copy.notAdvice}</p>
            </div>
        </TitledPage>
    );
}
