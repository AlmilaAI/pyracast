import { useTranslations } from "next-intl";
import type { Performance } from "./comparison-figures";
import { useComparisonNames } from "./comparison-names";

export type MarketChoice = Performance["gates"][number];

export function MarketChoiceControl({
    choices,
    value,
    onChoose,
}: {
    choices: readonly MarketChoice[];
    value: MarketChoice;
    onChoose: (choice: MarketChoice) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const names = useComparisonNames();
    // Where one forecast stood at both day-ahead gates, its button names both and the earlier hour.
    const joint = !choices.includes("sale");
    return (
        <div
            className="button-group day-choice market-choice"
            role="group"
            aria-label={t("names.forecast")}
        >
            {choices.map((choice) => {
                const both = joint && choice === "plan";
                return (
                    <button
                        key={choice}
                        type="button"
                        className="button secondary"
                        aria-pressed={choice === value}
                        onClick={() => onChoose(choice)}
                    >
                        <span>
                            {both
                                ? t("sale_and_plan_forecast")
                                : names.forecast(choice)}
                        </span>{" "}
                        <small>{t(`until.${both ? "sale" : choice}`)}</small>
                    </button>
                );
            })}
        </div>
    );
}
