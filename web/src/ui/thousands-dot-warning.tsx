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

export function thousandsDotText(
    issue: ThousandsDotIssue,
    unit: string,
    format: ReturnType<typeof useFormat>,
    t: ConfigTranslate,
): string {
    return issue.kind === "multi_dot"
        ? t("multiDotThousands", {
              typed: issue.typed,
              whole: issue.whole,
          })
        : t("ambiguousThousandsDot", {
              typed: issue.typed,
              whole: issue.whole,
              decimal: format.recorded(issue.decimal),
              unit,
          });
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

export function ThousandsDotWarning({
    issue,
    unit,
    onConfirm,
}: {
    issue: ThousandsDotIssue;
    unit: string;
    onConfirm: (typed: string) => void;
}) {
    const t = useTranslations("PlantConfiguration");
    const format = useFormat();
    return (
        <div className="field-dot-warning">
            <Notice error>{thousandsDotText(issue, unit, format, t)}</Notice>
            {issue.kind === "single_dot" && (
                <button
                    className="button secondary"
                    type="button"
                    onClick={() => onConfirm(issue.typed)}
                >
                    {t("confirmDecimalValue", {
                        decimal: format.recorded(issue.decimal),
                        unit,
                    })}
                </button>
            )}
        </div>
    );
}
