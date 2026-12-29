import {
    canPriceKupst,
    kupstOfHour,
    kupstRules,
    plantKinds,
    type Charge,
    type Hour,
    type KupstRules,
    type PlantKind,
} from "@/lib/kupst";
import { ruleOn, type MarketRuleBook } from "@/lib/market-rules";
import type { SystemDirection } from "@/lib/imbalance";
import {
    countsConsumption,
    hourName,
    readHour,
    type HourField,
    type HourText,
    type InputProblem,
} from "@/features/public-site/kupst-input";
import { formatInputNumber } from "@/features/public-site/number-input";
import { hourSpan } from "../gates";
import type { MarketHour } from "../market-days";
import { scaleTop } from "../money-scale";

export const sampleDay = "2026-11-15";
export const scenarios = [
    { id: "surprise", label: "Planda yoktu" },
    { id: "absent", label: "Gelmedi" },
    { id: "late", label: "Geç geldi" },
] as const;
type Cloud = {
    mode: (typeof scenarios)[number]["id"];
    centre: number;
};
export const forecastCentre = 10.5;
const clearSky = [0.9, 3.4, 6.1, 8.3, 9.6, 10, 9.3, 7.4, 4.6, 1.5];
const cloudDepth = 0.2;
export const firstHour = 8;
export const lastHour = firstHour + clearSky.length - 1;

export type Plant = { kind: PlantKind; faults: boolean };
type Own = {
    day: string;
    hour: number;
    text: HourText;
    read: Hour;
    priced: boolean;
    prices: MarketHour[] | null;
    typedPrices: boolean;
};
type Frame = {
    energyTop: number;
    moneyTop: number;
    reach: number;
    priceTop: number;
};
type Sheet = {
    day: string;
    hours: Hour[];
    index: number;
    prices: MarketHour[] | null;
    priced?: boolean;
    priceSource?: "day" | "hour";
    sourceHour?: {
        hour: number;
        label: string;
        direction: SystemDirection;
    };
};
export type State = {
    show: "example" | "own" | "sheet";
    plant: Plant;
    example: {
        cloud: Cloud;
        hour: number;
        day: string;
        prices: MarketHour[];
    };
    own: Own | null;
    sheet: Sheet | null;
    frame: Frame;
};
export type Action =
    | { type: "case"; mode: Cloud["mode"] }
    | { type: "cloud"; centre: number }
    | { type: "hour"; hour: number }
    | { type: "field"; field: HourField; value: string }
    | { type: "pull"; field: HourField; value: number }
    | { type: "settle" }
    | { type: "day"; day: string; prices: MarketHour[] | null }
    | { type: "plant"; plant: Plant }
    | {
          type: "paste";
          hours: Hour[];
          index: number;
          priceSource?: "day" | "hour";
          sourceHour?: {
              hour: number;
              label: string;
              direction: SystemDirection;
          };
      }
    | { type: "show"; show: State["show"] }
    | { type: "open"; own: Own; plant: Plant };

function exampleHours(
    prices: readonly MarketHour[],
    { mode, centre }: Cloud,
): Hour[] {
    return prices.map(({ hour, dayAheadPrice, systemMarginalPrice }, index) => {
        const peak = clearSky[index]!;
        const shaded = (at: number) =>
            Number(
                (
                    peak *
                    (1 - cloudDepth * Math.exp(-0.7 * (hour - at) ** 2))
                ).toFixed(1),
            );
        return {
            planMwh:
                mode === "surprise"
                    ? peak
                    : shaded(mode === "late" ? forecastCentre : centre),
            producedMwh: mode === "absent" ? peak : shaded(centre),
            dayAheadPrice,
            systemMarginalPrice,
        };
    });
}

function textOf(row: Hour): HourText {
    return {
        planMwh: formatInputNumber(row.planMwh),
        producedMwh: formatInputNumber(row.producedMwh),
        dayAheadPrice: formatInputNumber(row.dayAheadPrice),
        systemMarginalPrice: formatInputNumber(row.systemMarginalPrice),
    };
}

function readOwn(
    text: HourText,
    kind: PlantKind,
    { read: earlier, priced }: Pick<Own, "read" | "priced">,
): Pick<Own, "read" | "priced"> {
    const read = readHour(text, kind);
    if ("hour" in read) return { read: read.hour, priced: true };
    if (text.dayAheadPrice || text.systemMarginalPrice)
        return { read: earlier, priced };
    const energy = readHour(
        { ...text, dayAheadPrice: "0", systemMarginalPrice: "0" },
        kind,
    );
    return {
        read: "hour" in energy ? energy.hour : earlier,
        priced: false,
    };
}

function withPrices(own: Own, kind: PlantKind): Own {
    const market = own.prices?.find(({ hour }) => hour === own.hour);
    const text = {
        ...own.text,
        dayAheadPrice: market ? formatInputNumber(market.dayAheadPrice) : "",
        systemMarginalPrice: market
            ? formatInputNumber(market.systemMarginalPrice)
            : "",
    };
    return { ...own, text, ...readOwn(text, kind, own), typedPrices: false };
}

function repriceSheet(
    sheet: Sheet,
    day: string,
    prices: MarketHour[] | null,
): Sheet {
    if (!sheet.priceSource) return { ...sheet, day, prices };
    if (sheet.priceSource === "day") {
        const byHour = new Map(prices?.map((e) => [e.hour, e]));
        if (!byHour.size) return { ...sheet, day, prices, priced: false };
        let priced = true;
        const hours = sheet.hours.map((row, h) => {
            const m = byHour.get(h);
            if (!m && (row.planMwh !== 0 || row.producedMwh !== 0))
                priced = false;
            return {
                ...row,
                dayAheadPrice: m?.dayAheadPrice ?? 0,
                systemMarginalPrice: m?.systemMarginalPrice ?? 0,
            };
        });
        return { ...sheet, day, prices, hours, priced };
    }
    const refHour = sheet.sourceHour?.hour;
    const match =
        refHour !== undefined
            ? prices?.find(({ hour }) => hour === refHour)
            : undefined;
    if (!match) return { ...sheet, day, prices, priced: false };
    const hours = sheet.hours.map((row) => ({
        ...row,
        dayAheadPrice: match.dayAheadPrice,
        systemMarginalPrice: match.systemMarginalPrice,
    }));
    return {
        ...sheet,
        day,
        prices,
        hours,
        priced: true,
        sourceHour: {
            hour: match.hour,
            label: hourSpan(match.hour),
            direction: match.direction,
        },
    };
}

function sheetIndex(hours: Hour[], index: number): number {
    if (hours.length !== 24)
        return Math.min(Math.max(index, 0), hours.length - 1);
    const busy = hours.flatMap((c, id) =>
        c.planMwh || c.producedMwh ? [id] : [],
    );
    const from = Math.min(firstHour, ...busy);
    const to = Math.max(lastHour, ...busy);
    if (index >= from && index <= to) return index;
    return busy[0] ?? from;
}

function currentHour(state: State): Own {
    if (state.show === "own") return state.own!;
    if (state.show === "sheet") {
        const { day, hours, index, prices, priced, priceSource } = state.sheet!;
        const safeIndex = sheetIndex(hours, index);
        const read = hours[safeIndex]!;
        return {
            day,
            hour: safeIndex,
            text: textOf(read),
            read,
            priced: priced ?? true,
            prices,
            typedPrices: priceSource !== "day",
        };
    }
    const { day, hour, prices, cloud } = state.example;
    const read = exampleHours(prices, cloud)[hour - firstHour]!;
    return {
        day,
        hour,
        text: textOf(read),
        read,
        priced: true,
        prices,
        typedPrices: false,
    };
}

function edited(state: State, field: HourField, value: string): State {
    const before = currentHour(state);
    const text = { ...before.text, [field]: value };
    const pricing =
        field === "dayAheadPrice" || field === "systemMarginalPrice";
    return {
        ...state,
        show: "own",
        own: {
            ...before,
            text,
            ...readOwn(text, state.plant.kind, before),
            typedPrices: before.typedPrices || pricing,
        },
    };
}

function moved(state: State, action: Action): State {
    const { example } = state;
    switch (action.type) {
        case "case":
            return {
                ...state,
                show: "example",
                example: {
                    ...example,
                    // A late cloud is charged most where it ends up.
                    hour: action.mode === "late" ? 14 : 13,
                    cloud: {
                        mode: action.mode,
                        centre: action.mode === "late" ? 14 : 13,
                    },
                },
            };
        case "cloud":
            return {
                ...state,
                example: {
                    ...example,
                    hour: Math.round(action.centre),
                    cloud: { ...example.cloud, centre: action.centre },
                },
            };
        case "hour": {
            const { hour } = action;
            if (state.show === "example") {
                if (hour >= firstHour && hour <= lastHour)
                    return { ...state, example: { ...example, hour } };
                const own = { ...currentHour(state), hour };
                return {
                    ...state,
                    show: "own",
                    own: withPrices(own, state.plant.kind),
                };
            }
            if (state.show === "sheet")
                return { ...state, sheet: { ...state.sheet!, index: hour } };
            const own = { ...state.own!, hour };
            return {
                ...state,
                own: own.typedPrices ? own : withPrices(own, state.plant.kind),
            };
        }
        case "field":
            return edited(state, action.field, action.value);
        case "pull":
            return edited(
                state,
                action.field,
                formatInputNumber(Number(action.value.toFixed(2))),
            );
        case "day": {
            const { day, prices } = action;
            if (state.show === "sheet")
                return {
                    ...state,
                    sheet: repriceSheet(state.sheet!, day, prices),
                };
            if (state.show === "example" && prices)
                return { ...state, example: { ...example, day, prices } };
            return {
                ...state,
                show: "own",
                own: withPrices(
                    { ...(state.own ?? currentHour(state)), day, prices },
                    state.plant.kind,
                ),
            };
        }
        case "plant": {
            const { plant } = action;
            const own = state.own && {
                ...state.own,
                ...readOwn(state.own.text, plant.kind, state.own),
            };
            return { ...state, plant, own };
        }
        case "paste": {
            const before = currentHour(state);
            return {
                ...state,
                show: "sheet",
                sheet: {
                    day: before.day,
                    hours: action.hours,
                    index: sheetIndex(action.hours, action.index),
                    prices: before.prices,
                    priced: true,
                    priceSource: action.priceSource,
                    sourceHour: action.sourceHour,
                },
            };
        }
        case "show":
            return { ...state, show: action.show };
        case "open":
            return {
                ...state,
                show: "own",
                own: action.own,
                plant: action.plant,
            };
        case "settle":
            return state;
    }
}

export type Column = { id: number; label: string; charge: Charge | null };
export type View = ReturnType<typeof viewOf>;

const activeDay = (state: State) =>
    state.show === "example"
        ? state.example.day
        : state.show === "own"
          ? state.own!.day
          : state.sheet!.day;

const hoursBetween = (from: number, to: number) =>
    Array.from({ length: to - from + 1 }, (_, index) => from + index);

const pad = (hour: number) => String(hour).padStart(2, "0");

const chargesOf = (columns: Column[]) =>
    columns.flatMap(({ charge }) => charge ?? []);

function columnsOf(state: State, rules: KupstRules) {
    if (state.show === "example") {
        const { prices, cloud, hour } = state.example;
        const columns = exampleHours(prices, cloud).map(
            (row, index): Column => ({
                id: firstHour + index,
                label: pad(firstHour + index),
                charge: kupstOfHour(row, rules),
            }),
        );
        return { columns, picked: hour, charges: chargesOf(columns) };
    }
    if (state.show === "own") {
        const { hour, read } = state.own!;
        const columns = hoursBetween(
            Math.min(hour, firstHour),
            Math.max(hour, lastHour),
        ).map((id): Column => ({
            id,
            label: pad(id),
            charge: id === hour ? kupstOfHour(read, rules) : null,
        }));
        return { columns, picked: hour, charges: chargesOf(columns) };
    }
    const { hours, index } = state.sheet!;
    const charges = hours.map((row) => kupstOfHour(row, rules));
    const day = hours.length === 24;
    const busy = charges.flatMap((c, id) =>
        c.planMwh || c.producedMwh || c.amount ? [id] : [],
    );
    // Hours without plan, production or charge at both ends of the day are
    // the night; the hours of the example always stay.
    const shown = day
        ? hoursBetween(
              Math.min(firstHour, ...busy),
              Math.max(lastHour, ...busy),
          )
        : charges.map((_, id) => id);
    const picked = shown.includes(index) ? index : (busy[0] ?? shown[0]!);
    return {
        columns: shown.map((id): Column => ({
            id,
            label: day ? pad(id) : String(id + 1),
            charge: charges[id]!,
        })),
        picked,
        charges,
    };
}

function hourLabel(state: State, picked: number) {
    return state.show === "sheet"
        ? hourName(picked, state.sheet!.hours.length)
        : hourSpan(picked);
}

const bySign = (gap: number): SystemDirection =>
    gap > 0 ? "deficit" : gap < 0 ? "surplus" : "balanced";

function pricesInBounds(book: MarketRuleBook, day: string, charge: Charge) {
    const floor = ruleOn(book, "market.priceFloor", day)?.value;
    const ceiling = ruleOn(book, "market.priceCeiling", day)?.value;
    return (
        floor !== undefined &&
        ceiling !== undefined &&
        charge.dayAheadPrice >= floor &&
        charge.dayAheadPrice <= ceiling &&
        charge.systemMarginalPrice >= floor &&
        charge.systemMarginalPrice <= ceiling
    );
}

export function viewOf(book: MarketRuleBook, state: State) {
    const day = activeDay(state);
    const { kind, faults } = state.plant;
    // Every accepted date lies inside the span of the rules.
    const rules = kupstRules(book, kind, faults, day)!;
    const current = currentHour(state);
    const { columns, picked, charges } = columnsOf(state, rules);
    const read = readHour(current.text, kind);
    const problems: Partial<Record<HourField, InputProblem>> =
        "problems" in read ? read.problems : {};
    const charge = columns.find(({ id }) => id === picked)!.charge!;
    const netDraw =
        !countsConsumption(kind) && charges.some((c) => c.producedMwh < 0);
    const market = current.typedPrices
        ? undefined
        : current.prices?.find(({ hour }) => hour === picked);
    const sheetDir =
        state.show === "sheet" && state.sheet!.priceSource === "hour"
            ? state.sheet!.sourceHour?.direction
            : undefined;
    const priced = current.priced && !netDraw;
    const stale = current.priced && Object.keys(problems).length > 0;
    const whole = state.show !== "sheet" || state.sheet!.hours.length === 24;
    return {
        ...state,
        day,
        rules,
        columns,
        picked,
        charge,
        charges,
        text: current.text,
        problems,
        typedPrices: current.typedPrices,
        priced,
        netDraw,
        // The last figures that could be read stay on screen while one is typed.
        stale,
        label: hourLabel(state, picked),
        dayPrices: current.prices,
        sheetPriceSource:
            state.show === "sheet" ? (state.sheet!.priceSource ?? null) : null,
        sheetSourceLabel:
            state.show === "sheet"
                ? (state.sheet!.sourceHour?.label ?? null)
                : null,
        canOpenImbalance:
            whole &&
            priced &&
            !stale &&
            pricesInBounds(book, day, charge) &&
            !kind.startsWith("unlicensed"),
        total: Number(charges.reduce((sum, c) => sum + c.amount, 0).toFixed(9)),
        whole,
        // The sun is up between these hours on the longest day.
        hours:
            state.show === "sheet"
                ? columns.map(({ id }) => id)
                : hoursBetween(Math.min(5, picked), Math.max(20, picked)),
        direction:
            market?.direction ??
            sheetDir ??
            bySign(charge.systemMarginalPrice - charge.dayAheadPrice),
    };
}

const readyMoney = 200;
const readyPrice = 2000;

function frameOf(book: MarketRuleBook, state: State): Frame {
    const view = viewOf(book, state);
    const { rules, charge, show, example } = view;
    const charges =
        show === "example"
            ? example.prices.flatMap((price, index) => {
                  const clear = clearSky[index]!;
                  const shaded = clear * (1 - cloudDepth);
                  return [
                      { planMwh: clear, producedMwh: shaded },
                      { planMwh: shaded, producedMwh: clear },
                  ].map((energy) =>
                      kupstOfHour({ ...price, ...energy }, rules),
                  );
              })
            : view.charges;
    const most = (values: number[]) => Math.max(0, ...values);
    const energy = most(
        charges.flatMap((c) => [c.planMwh + c.toleranceMwh, c.producedMwh]),
    );
    const miss = charge.planMwh ? charge.deviationMwh / charge.planMwh : 1;
    return {
        energyTop: (energy || 1) * 1.04,
        moneyTop: scaleTop(most(charges.map((c) => c.amount)), readyMoney),
        reach: miss <= 0.35 ? 0.4 : Math.max(1, miss * 1.1),
        priceTop: scaleTop(charge.price, readyPrice),
    };
}

export function reduce(book: MarketRuleBook, state: State, action: Action) {
    const next = moved(state, action);
    const frame = frameOf(book, next);
    const { energyTop, moneyTop, reach, priceTop } = state.frame;
    // A scale never changes under the finger or while a number is typed.
    if (action.type === "field")
        return { ...next, frame: { ...frame, energyTop, moneyTop } };
    if (action.type === "pull")
        return { ...next, frame: { ...frame, reach, priceTop } };
    return { ...next, frame };
}

export function startOf(book: MarketRuleBook, prices: MarketHour[]): State {
    const state: State = {
        show: "example",
        plant: { kind: "licensed", faults: false },
        example: {
            cloud: { mode: "surprise", centre: 13 },
            hour: 13,
            day: sampleDay,
            prices,
        },
        own: null,
        sheet: null,
        frame: { energyTop: 1, moneyTop: 1, reach: 1, priceTop: 1 },
    };
    return { ...state, frame: frameOf(book, state) };
}

export function chargeWithoutFloor(hour: Hour, rules: KupstRules) {
    return kupstOfHour(hour, {
        ...rules,
        priceFloor: { ...rules.priceFloor, value: 0 },
    }).amount;
}

export function openLink(
    params: URLSearchParams | null,
    book: MarketRuleBook,
): Extract<Action, { type: "open" }> | null {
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
        !canPriceKupst(book, day)
    )
        return null;
    const read = readHour(text, kind);
    if (!("hour" in read)) return null;
    return {
        type: "open",
        plant: { kind, faults: faults === "1" && kind === "licensed" },
        own: {
            day,
            hour: Number(hour),
            text,
            read: read.hour,
            priced: true,
            prices: null,
            typedPrices: true,
        },
    };
}

export function linkFields({ day, picked, plant, charge }: View) {
    const {
        planMwh: plan,
        producedMwh: actual,
        dayAheadPrice: ptf,
        systemMarginalPrice: smf,
    } = textOf(charge);
    const { kind, faults } = plant;
    return {
        day,
        hour: picked,
        kind,
        faults: Number(faults),
        plan,
        actual,
        ptf,
        smf,
    };
}

export function imbalanceFields({
    day,
    picked,
    plant,
    charge,
    direction,
}: Pick<View, "day" | "picked" | "plant" | "charge" | "direction">) {
    const { planMwh, producedMwh, dayAheadPrice, systemMarginalPrice } =
        textOf(charge);
    return {
        day,
        hour: picked,
        plant: plant.kind,
        faults: Number(plant.faults),
        direction,
        group: 0,
        linked: 1,
        plan: planMwh,
        soldMwh: planMwh,
        producedMwh,
        dayAheadPrice,
        systemMarginalPrice,
    };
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
