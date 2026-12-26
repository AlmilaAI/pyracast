import {
    kupstOfHour,
    kupstRules,
    plantKinds,
    type Charge,
    type Hour,
    type KupstRules,
    type PlantKind,
} from "@/lib/kupst";
import type { MarketRuleBook } from "@/lib/market-rules";
import { readHour, type HourText } from "@/features/public-site/kupst-input";
import { formatInputNumber } from "@/features/public-site/number-input";
import type { MarketHour } from "../market-days.server";

export const scenarios = [
    { id: "surprise", label: "Beklenmedik" },
    { id: "absent", label: "Gelmedi" },
    { id: "late", label: "Gecikti" },
] as const;
export type Cloud = {
    mode: (typeof scenarios)[number]["id"];
    centre: number;
    depth: number;
};
export const initialCloud: Cloud = { mode: "surprise", centre: 13, depth: 20 };
export const expectedCentre = 10.5;
const clearSky = [0.9, 3.4, 6.1, 8.3, 9.6, 10, 9.3, 7.4, 4.6, 1.5];

export function example(
    prices: MarketHour[],
    { mode, centre, depth }: Cloud,
): Hour[] {
    return prices.map(({ hour, dayAheadPrice, systemMarginalPrice }, index) => {
        const peak = clearSky[index]!;
        const shaded = (at: number) =>
            Number(
                (
                    peak *
                    (1 - (depth / 100) * Math.exp(-0.7 * (hour - at) ** 2))
                ).toFixed(1),
            );
        return {
            planMwh:
                mode === "surprise"
                    ? peak
                    : shaded(mode === "late" ? expectedCentre : centre),
            producedMwh: mode === "absent" ? peak : shaded(centre),
            dayAheadPrice,
            systemMarginalPrice,
        };
    });
}

export function fields(row: Hour): HourText {
    return {
        planMwh: formatInputNumber(row.planMwh),
        producedMwh: formatInputNumber(row.producedMwh),
        dayAheadPrice: formatInputNumber(row.dayAheadPrice),
        systemMarginalPrice: formatInputNumber(row.systemMarginalPrice),
    };
}

export function result(hours: Hour[], rules: KupstRules) {
    const charges = hours.map((hour) => kupstOfHour(hour, rules));
    const total = Number(
        charges.reduce((sum, c) => sum + c.amount, 0).toFixed(9),
    );
    return { charges, total };
}

export function withoutFloor(hour: Hour, rules: KupstRules) {
    return kupstOfHour(hour, {
        ...rules,
        priceFloor: { ...rules.priceFloor, value: 0 },
    }).amount;
}

export type Settings = { day: string; kind: PlantKind; faults: boolean };
export type Selection = Settings & { hour: number; text: HourText };
export function fromLink(
    params: URLSearchParams | null,
    book: MarketRuleBook,
): Selection | null {
    if (!params) return null;
    const kind = plantKinds.find((k) => k === params.get("kind"));
    const faults = params.get("faults");
    const day = params.get("day") ?? "";
    const hour = params.get("hour") ?? "";
    const text = {
        planMwh: params.get("plan") ?? "",
        producedMwh: params.get("actual") ?? "",
        dayAheadPrice: params.get("ptf") ?? "",
        systemMarginalPrice: params.get("smf") ?? "",
    };
    if (
        !kind ||
        !/^(0|1)$/.test(faults ?? "") ||
        !/^([0-9]|1[0-9]|2[0-3])$/.test(hour) ||
        !kupstRules(book, kind, faults === "1", day) ||
        !("hour" in readHour(text, kind))
    )
        return null;
    return {
        kind,
        day,
        hour: Number(hour),
        faults: faults === "1" && kind === "licensed",
        text,
    };
}

export function linkFields(
    { day, kind, faults }: Settings,
    hour: number,
    c: Charge,
) {
    const {
        planMwh: plan,
        producedMwh: actual,
        dayAheadPrice: ptf,
        systemMarginalPrice: smf,
    } = fields(c);
    return { day, hour, kind, faults: Number(faults), plan, actual, ptf, smf };
}

export function csv(charges: Charge[]) {
    const lines = charges.map((c, index) =>
        [
            charges.length === 24 ? index : index + 1,
            c.planMwh,
            c.producedMwh,
            c.dayAheadPrice,
            c.systemMarginalPrice,
            c.beyondToleranceMwh,
            c.price,
            c.amount,
        ]
            .map(formatInputNumber)
            .join(";"),
    );
    return (
        "\uFEFF" +
        [
            (charges.length === 24 ? "Saat" : "Satır") +
                ";Plan (MWh);Üretim (MWh);PTF (TL/MWh);SMF (TL/MWh);Aşım (MWh);Fiyat (TL/MWh);KÜPST (TL)",
            ...lines,
        ].join("\r\n")
    );
}
