import type { Sheet, SheetCell } from "@/lib/export-file";
import { formatClockMinutes } from "@/lib/format/time";
import type { homeCopy } from "../home-copy";

type SheetCopy = (typeof homeCopy)["tr"]["home"]["sheet"];

const mwh = (kwh: number): SheetCell => ({
    kind: "number",
    value: kwh / 1000,
    decimals: 3,
});

/** The example's daylight hours; an hour stopped by the outage stays in with zero. */
export function exampleSheet(
    copy: SheetCopy,
    day: string,
    kwh: readonly number[],
    daylight: readonly boolean[],
    outage: string | null,
): Sheet {
    const clock = (hour: number): SheetCell => ({
        kind: "time",
        clock: formatClockMinutes(hour * 60),
        offset: null,
    });
    return {
        notice: copy.title,
        name: copy.name,
        columns: ["day", "time", "time", "number"],
        header: [copy.date, copy.start, copy.end, copy.forecast],
        rows: kwh.flatMap((value, hour) =>
            daylight[hour]
                ? [
                      [
                          { kind: "day", day } as const,
                          clock(hour),
                          clock(hour + 1),
                          mwh(value),
                      ],
                  ]
                : [],
        ),
        facts: {
            name: copy.about,
            header: [copy.item, copy.value],
            rows: [
                [copy.example, copy.title],
                [copy.basis, copy.conditions],
                [copy.zone, copy.time],
                ...(outage ? [[copy.outage, outage] as const] : []),
                [copy.total, mwh(kwh.reduce((sum, value) => sum + value, 0))],
            ],
        },
    };
}
