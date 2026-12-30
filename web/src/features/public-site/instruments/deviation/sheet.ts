import type { Language } from "@/i18n/language";
import type { Sheet, SheetCell } from "@/lib/export-file";
import { daysInMonth } from "@/lib/market-month";
import { gapLabel, labels, monthName, pad2 } from "./copy";
import { kurus, type Result, type Summary } from "./model";

export function templateSheet(month: string, language: Language): Sheet {
    const t = labels(language);
    const days = daysInMonth(month);
    const rows: SheetCell[][] = [];
    for (let d = 0; d < days; d++) {
        const day = `${month}-${pad2(d + 1)}`;
        for (let h = 0; h < 24; h++) {
            rows.push([
                {
                    kind: "moment",
                    wall: `${day}T${pad2(h)}:00:00`,
                    offset: null,
                },
                null,
                null,
                null,
            ]);
        }
    }
    return {
        name: monthName(month, language),
        columns: ["moment", "number", "number", "number"],
        header: [
            t.hour,
            `${t.sold} (MWh)`,
            `${t.plan} (MWh)`,
            `${t.output} (MWh)`,
        ],
        rows,
    };
}

export function costSheet(result: Result, language: Language): Sheet {
    const tr = language === "tr";
    const t = labels(language);
    const { month, plant, faultThreshold } = result;
    const facts: [string, SheetCell][] = [
        [tr ? "Dönem" : "Period", month],
        [tr ? "Saat dilimi" : "Time zone", t.time],
        [tr ? "Santral" : "Plant", t[plant.kind]],
        [t.output, t.outputBasis(month)],
        [tr ? "Kapsam" : "Scope", t.scope(plant.kind === "storage")],
        [tr ? "Kaynak" : "Source", t.source(result.checked)],
        [tr ? "Uzlaştırma" : "Settlement", t.settlement(result.settled)],
    ];
    const status = t.status(result);
    if (status) facts.push([tr ? "Kural" : "Rule", status]);
    if (plant.kind === "licensed" && faultThreshold !== null)
        facts.push([t.faults, t.faultBand(faultThreshold, plant.manyFaults)]);
    function add(label: string, summary: Summary) {
        const prefix =
            label + (summary.priced < summary.count ? " · " + t.subtotal : "");
        facts.push([prefix + " · " + t.coverage, t.coverageText(summary)]);
        for (const key of ["loss", "kupst", "combined"] as const) {
            const open = summary.open && key !== "kupst" ? " · " + t.open : "";
            facts.push([
                prefix + " · " + t[key] + " (TL)" + open,
                summary.cost
                    ? {
                          kind: "number",
                          value: kurus(summary.cost[key]),
                          decimals: 2,
                      }
                    : null,
            ]);
        }
    }
    add(month, result.summary);
    for (const { day, summary } of result.days) add(day, summary);
    return {
        name: tr ? "Saatler" : "Hours",
        columns: [
            "day",
            "time",
            "number",
            "number",
            "number",
            "number",
            "number",
            "number",
            "text",
            ...(result.summary.open ? ["text" as const] : []),
        ],
        header: [
            tr ? "Tarih" : "Date",
            t.hour,
            ...[t.sold, t.plan, t.output].map((name) => name + " (MWh)"),
            ...[t.loss, t.kupst, t.combined].map((name) => name + " (TL)"),
            t.gaps,
            ...(result.summary.open ? [t.openColumn] : []),
        ],
        rows: result.days.flatMap(({ hours }) =>
            hours.map(
                ({
                    day,
                    clock,
                    energy,
                    hourlyKupst,
                    cost,
                    gaps,
                    unpublished,
                    imbalanceOpen,
                }): SheetCell[] => [
                    { kind: "day", day },
                    { kind: "time", clock, offset: null },
                    ...energy.map((value): SheetCell =>
                        value === null
                            ? null
                            : { kind: "number", value: Number(value) },
                    ),
                    cost
                        ? {
                              kind: "number",
                              value: cost.loss.toNumber(),
                              decimals: 2,
                          }
                        : null,
                    cost || hourlyKupst
                        ? {
                              kind: "number",
                              value: (cost
                                  ? cost.kupst
                                  : hourlyKupst!
                              ).toNumber(),
                              decimals: 2,
                          }
                        : null,
                    cost
                        ? {
                              kind: "number",
                              value: cost.combined.toNumber(),
                              decimals: 2,
                          }
                        : null,
                    unpublished
                        ? t.unpublished
                        : gaps.map((key) => gapLabel(key, language)).join(", "),
                    ...(result.summary.open
                        ? [imbalanceOpen ? t.open : null]
                        : []),
                ],
            ),
        ),
        facts: {
            name: tr ? "Özet" : "Summary",
            header: tr ? ["Kalem", "Değer"] : ["Item", "Value"],
            rows: facts,
        },
    };
}
