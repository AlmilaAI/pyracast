import type { Language } from "@/i18n/language";
import type { Sheet, SheetCell } from "@/lib/export-file";
import { kurus, type Result, type Summary } from "./model";
import { labels } from "./copy";

export function costSheet(result: Result, language: Language): Sheet {
    const tr = language === "tr";
    const t = labels(language);
    const { period, plant } = result;
    const facts: [string, SheetCell][] = [
        [tr ? "Dönem" : "Period", period],
        [tr ? "Saat dilimi" : "Time zone", t.time],
        [tr ? "Santral" : "Plant", t[plant.kind]],
        [t.output, t.outputBasis(period)],
        [tr ? "Kapsam" : "Scope", t.scope],
        [tr ? "Kaynak" : "Source", t.source(result.checked)],
        [tr ? "Uzlaştırma" : "Settlement", t.settlement(result.settled)],
        [tr ? "Kural" : "Rule", t.status(result)],
    ];
    if (plant.kind === "licensed")
        facts.push([t.faults, { kind: "number", value: plant.faults }]);
    function add(label: string, summary: Summary) {
        const prefix =
            label + (summary.priced < summary.count ? " · " + t.subtotal : "");
        facts.push([prefix + " · " + t.coverage, t.coverageText(summary)]);
        for (const key of ["loss", "kupst", "combined"] as const) {
            facts.push([
                prefix + " · " + t[key] + " (TL)",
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
    add(period, result.summary);
    if (result.days.length > 1)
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
        ],
        header: [
            tr ? "Tarih" : "Date",
            t.hour,
            ...[t.sold, t.plan, t.output].map((name) => name + " (MWh)"),
            ...[t.loss, t.kupst, t.combined].map((name) => name + " (TL)"),
            t.gaps,
        ],
        rows: result.days.flatMap(({ hours }) =>
            hours.map(({ day, clock, energy, cost, gaps }): SheetCell[] => [
                { kind: "day", day },
                { kind: "time", clock, offset: null },
                ...energy.map((value): SheetCell =>
                    value === null
                        ? null
                        : { kind: "number", value: Number(value) },
                ),
                ...(["loss", "kupst", "combined"] as const).map(
                    (key): SheetCell =>
                        cost
                            ? {
                                  kind: "number",
                                  value: cost[key].toNumber(),
                                  decimals: 2,
                              }
                            : null,
                ),
                gaps.map((key) => t[key]).join(", "),
            ]),
        ),
        facts: {
            name: tr ? "Özet" : "Summary",
            header: tr ? ["Kalem", "Değer"] : ["Item", "Value"],
            rows: facts,
        },
    };
}
