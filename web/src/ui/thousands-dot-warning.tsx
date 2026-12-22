"use client";
import { useTranslations } from "next-intl";
import {
    otherUnitEquivalent,
    type ExistingPlantUnit,
    type ThousandsDotIssue,
} from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { Notice } from "@/ui/ui";

type ConfigTranslate = ReturnType<typeof useTranslations<"PlantConfiguration">>;

function formatWholeChoice(
    whole: string,
    format: ReturnType<typeof useFormat>,
    decimals?: number,
): string {
    return decimals === undefined
        ? format.recorded(Number(whole))
        : format.editableHourly(Number(whole), {
              scale: 1,
              hourly_decimals: decimals,
          });
}

function formatChoice(
    value: number,
    format: ReturnType<typeof useFormat>,
    decimals?: number,
): string {
    return decimals === undefined
        ? format.recorded(value)
        : format.hourly(value, { scale: 1, hourly_decimals: decimals });
}

export function thousandsDotText(
    issue: ThousandsDotIssue,
    unit: string,
    format: ReturnType<typeof useFormat>,
    t: ConfigTranslate,
    decimals?: number,
    allowDecimal = true,
): string {
    if (issue.kind === "multi_dot")
        return t("multiDotThousands", {
            typed: issue.typed,
            whole: issue.whole,
        });
    if (issue.kind === "multi_comma")
        return t("multiCommaThousands", {
            typed: issue.typed,
            whole: issue.whole,
        });
    const whole =
        decimals === undefined
            ? issue.whole
            : formatWholeChoice(issue.whole, format, decimals);
    if (!allowDecimal)
        return t(
            issue.kind === "single_comma"
                ? "thousandsCommaWholeOnly"
                : "thousandsDotWholeOnly",
            {
                typed: issue.typed,
                whole,
                unit,
            },
        );
    return t(
        issue.kind === "single_comma"
            ? "ambiguousThousandsComma"
            : "ambiguousThousandsDot",
        {
            typed: issue.typed,
            whole,
            decimal: formatChoice(issue.decimal, format, decimals),
            unit,
        },
    );
}

export function useEquivalentHint(
    value: number | null | undefined,
    unit: ExistingPlantUnit,
    suppressed = false,
): string | undefined {
    const format = useFormat();
    if (suppressed) return undefined;
    const eq = otherUnitEquivalent(value, unit);
    return eq ? `= ${format.recordedQuantity(eq.value, eq.unit)}` : undefined;
}

type ThousandsDotProps = {
    issue: ThousandsDotIssue;
    unit: string;
    decimals?: number;
    allowDecimal?: boolean;
    onUseWhole?: (whole: string) => void;
    onConfirm: (typed: string, decimal: number) => void;
};

export function ThousandsDotChoices({
    issue,
    unit,
    decimals,
    allowDecimal = true,
    onUseWhole,
    onConfirm,
}: ThousandsDotProps) {
    const t = useTranslations("PlantConfiguration");
    const format = useFormat();
    if (issue.kind === "multi_dot" || issue.kind === "multi_comma") return null;
    return (
        <div className="button-group">
            {onUseWhole && (
                <button
                    className="button secondary"
                    type="button"
                    onClick={() => onUseWhole(issue.whole)}
                >
                    {t("confirmWholeValue", {
                        whole: formatWholeChoice(issue.whole, format, decimals),
                        unit,
                    })}
                </button>
            )}
            {allowDecimal && (
                <button
                    className="button secondary"
                    type="button"
                    onClick={() => onConfirm(issue.typed, issue.decimal)}
                >
                    {t("confirmDecimalValue", {
                        decimal: formatChoice(issue.decimal, format, decimals),
                        unit,
                    })}
                </button>
            )}
        </div>
    );
}

export function ThousandsDotWarning(props: ThousandsDotProps) {
    const { issue, unit, decimals, allowDecimal } = props;
    const t = useTranslations("PlantConfiguration");
    const format = useFormat();
    return (
        <div className="field-dot-warning">
            <Notice error>
                {thousandsDotText(
                    issue,
                    unit,
                    format,
                    t,
                    decimals,
                    allowDecimal,
                )}
            </Notice>
            <ThousandsDotChoices {...props} />
        </div>
    );
}
