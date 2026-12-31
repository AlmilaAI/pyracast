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
import { invalidPrice, type MarketRuleBook } from "@/lib/market-rules";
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
import { dayFor, noon, openingDay, yearOf } from "../day-range";
import { hourSpan } from "../gates";
import type { MarketHour } from "../market-days";
import { scaleTop } from "../money-scale";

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
const clearSky = [0.9, 3.4, 6.1, 8.3, 10, 9.6, 9.3, 7.4, 4.6, 1.5];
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
    direction?: SystemDirection;
};
type Frame = {
    energyTop: number;
    moneyTop: number;
    reach: number;
    priceTop: number;
};
type Sheet = {
    direction?: SystemDirection;
    day: string;
    hours: Hour[];
    index: number;
    prices: MarketHour[] | null;
    priced?: boolean;
    priceSource?: "day" | "uniform";
    previous: "own" | "example";
    sample: boolean;
};
export type State = {
    pending?: boolean;
    requestedDay?: string;
    show: "example" | "own" | "sheet";
    plant: Plant;
    today: string;
    // The hours whose prices stand in on a day without its own.
    sample: { day: string; prices: MarketHour[] };
    example: {
        cloud: Cloud;
        hour: number;
        day: string;
        // Chosen or shared; only the page's own opening day follows today.
        chosen?: boolean;
        prices: MarketHour[];
    };
    own: Own | null;
    sheet: Sheet | null;
    frame: Frame;
};
export type Action =
    | { type: "pending"; pending: boolean }
    | { type: "direction"; direction: SystemDirection }
    | { type: "requestedDay"; day: string }
    | { type: "today"; day: string }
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
          sample: boolean;
          hours: Hour[];
          index: number;
          priceSource?: "day" | "uniform";
      }
    | { type: "show"; show: State["show"] }
    | { type: "open"; own: Own; plant: Plant };

function exampleEnergy(hour: number, { mode, centre }: Cloud) {
    const peak = clearSky[hour - firstHour] ?? 0;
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
    };
}

function exampleHours(prices: readonly MarketHour[], cloud: Cloud): Hour[] {
    return prices.map(({ hour, dayAheadPrice, systemMarginalPrice }) => ({
        ...exampleEnergy(hour, cloud),
        dayAheadPrice,
        systemMarginalPrice,
    }));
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

// An hour without a price of its day shows none, never zero.
function pricedText({
    text,
    prices,
    hour,
}: Pick<Own, "text" | "prices" | "hour">): HourText {
    const market = prices?.find((row) => row.hour === hour);
    return {
        ...text,
        dayAheadPrice: market ? formatInputNumber(market.dayAheadPrice) : "",
        systemMarginalPrice: market
            ? formatInputNumber(market.systemMarginalPrice)
            : "",
    };
}

function withPrices(own: Own, kind: PlantKind): Own {
    const text = pricedText(own);
    return {
        ...own,
        text,
        ...readOwn(text, kind, own),
        direction: undefined,
        typedPrices: false,
    };
}

function repriceSheet(
    sheet: Sheet,
    day: string,
    prices: MarketHour[] | null,
): Sheet {
    if (sheet.priceSource !== "day")
        return { ...sheet, day, prices, direction: undefined };
    const byHour = new Map(prices?.map((e) => [e.hour, e]));
    let priced = byHour.size > 0;
    const hours = sheet.hours.map((row, h) => {
        const m = byHour.get(h);
        if (!m && (row.planMwh !== 0 || row.producedMwh !== 0)) priced = false;
        return {
            ...row,
            dayAheadPrice: m?.dayAheadPrice ?? 0,
            systemMarginalPrice: m?.systemMarginalPrice ?? 0,
        };
    });
    return { ...sheet, day, prices, hours, priced };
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
        const text = textOf(read);
        return {
            day,
            hour: safeIndex,
            text:
                priced === false
                    ? pricedText({ text, prices, hour: safeIndex })
                    : text,
            read,
            priced: priced ?? true,
            prices,
            typedPrices: priceSource !== "day",
            direction: state.sheet!.direction,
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
    const fromDay =
        state.show === "sheet" && state.sheet!.priceSource === "day";
    const text = {
        ...(fromDay ? pricedText(before) : before.text),
        [field]: value,
    };
    const pricing =
        field === "dayAheadPrice" || field === "systemMarginalPrice";
    return {
        ...state,
        show: "own",
        pending: false,
        own: {
            ...before,
            text,
            ...readOwn(text, state.plant.kind, before),
            typedPrices: before.typedPrices || pricing,
            direction: pricing ? undefined : before.direction,
        },
    };
}

function restoreHour(
    state: State,
    pending: boolean,
    { day, prices }: Pick<Sheet, "day" | "prices">,
): State {
    const previous = {
        ...state,
        show: state.sheet!.previous,
        sheet: null,
        pending,
    };
    const own = currentHour(previous);
    if (day === own.day) return previous;
    return {
        ...previous,
        show: "own",
        own: withPrices({ ...own, day, prices }, state.plant.kind),
    };
}

function fromLink(
    book: MarketRuleBook,
    state: State,
    { own, plant }: Extract<Action, { type: "open" }>,
): State {
    const { day } = own;
    const prices =
        day === state.example.day
            ? state.example.prices
            : standIn(book, { ...state, plant }, day);
    const example = prices && { ...state.example, day, prices, chosen: true };
    const sample =
        example && currentHour({ ...state, show: "example", example });
    if (
        sample &&
        plant.kind === "licensed" &&
        !plant.faults &&
        own.hour === sample.hour &&
        own.direction === example.prices[own.hour - firstHour]!.direction &&
        (Object.keys(sample.text) as HourField[]).every(
            (field) => sample.text[field] === own.text[field],
        )
    )
        return { ...state, plant, pending: false, show: "example", example };
    return {
        ...state,
        pending: false,
        show: "own",
        own,
        plant,
    };
}

// The sample's prices stand in where that day's limits allow every one of them.
function standIn(book: MarketRuleBook, { plant, sample }: State, day: string) {
    const limits = kupstRules(book, plant.kind, plant.faults, day)?.limits;
    const allowed =
        limits &&
        !sample.prices.some((row) =>
            invalidPrice(row, limits, row.direction === "balanced"),
        );
    return allowed ? sample.prices : null;
}

function changeDay(
    book: MarketRuleBook,
    state: State,
    action: Extract<Action, { type: "day" }>,
): State {
    const { day, prices } = action;
    if (
        state.show === "sheet" &&
        state.sheet!.priceSource === "uniform" &&
        day !== state.sheet!.day
    )
        return restoreHour(state, true, action);
    if (state.show === "sheet")
        return {
            ...state,
            sheet: repriceSheet(state.sheet!, day, prices),
        };
    const shown = prices ?? standIn(book, state, day);
    if (state.show === "example" && shown)
        return {
            ...state,
            example: { ...state.example, day, prices: shown, chosen: true },
        };
    return {
        ...state,
        show: "own",
        own: withPrices(
            { ...currentHour(state), day, prices },
            state.plant.kind,
        ),
    };
}

function openedOn(book: MarketRuleBook, today: string, sampleDay: string) {
    const opening = openingDay(book, today, (day) =>
        canPriceKupst(book, day, "licensed"),
    );
    return opening ? dayFor(yearOf(opening), today, sampleDay) : sampleDay;
}

function withToday(book: MarketRuleBook, state: State, today: string): State {
    const { example, sample } = state;
    const day = example.chosen
        ? example.day
        : openedOn(book, today, sample.day);
    return { ...state, today, example: { ...example, day } };
}

function moved(book: MarketRuleBook, state: State, action: Action): State {
    const { example } = state;
    switch (action.type) {
        case "pending":
            return state.show === "sheet"
                ? restoreHour(state, action.pending, state.sheet!)
                : { ...state, pending: action.pending, sheet: null };
        case "direction":
            return state.show === "sheet"
                ? {
                      ...state,
                      sheet: { ...state.sheet!, direction: action.direction },
                  }
                : {
                      ...state,
                      own: { ...state.own!, direction: action.direction },
                  };
        case "requestedDay":
            return { ...state, requestedDay: action.day };
        case "today":
            return withToday(book, state, action.day);
        case "case":
            return {
                ...state,
                show: "example",
                pending: false,
                example: {
                    ...example,
                    // A late cloud is charged most where it ends up.
                    hour: action.mode === "late" ? 14 : noon,
                    cloud: {
                        mode: action.mode,
                        centre: action.mode === "late" ? 14 : noon,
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
                return {
                    ...state,
                    sheet: {
                        ...state.sheet!,
                        index: hour,
                        direction: undefined,
                    },
                };
            const own = { ...state.own!, hour, direction: undefined };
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
                formatInputNumber(
                    action.field === "dayAheadPrice"
                        ? action.value
                        : Number(action.value.toFixed(2)),
                ),
            );
        case "day":
            return changeDay(book, state, action);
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
                pending: false,
                sheet: {
                    day: before.day,
                    hours: action.hours,
                    index: sheetIndex(action.hours, action.index),
                    prices: before.prices,
                    priced: true,
                    priceSource: action.priceSource,
                    previous:
                        state.show === "sheet"
                            ? state.sheet!.previous
                            : state.show,
                    sample: action.sample,
                },
            };
        }
        case "show":
            return { ...state, show: action.show, pending: false };
        case "open":
            return fromLink(book, state, action);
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

function examplePriceDay({ sample }: State, shown: Own) {
    const borrowed = shown.prices === sample.prices && shown.day !== sample.day;
    return borrowed && !shown.typedPrices ? sample.day : undefined;
}

export function viewOf(book: MarketRuleBook, state: State) {
    const day = activeDay(state);
    const { kind, faults } = state.plant;
    // Every accepted date lies inside the span of the rules.
    const rules = kupstRules(book, kind, faults, day)!;
    const current = currentHour(state);
    const { columns, picked, charges } = columnsOf(state, rules);
    const market = current.typedPrices
        ? undefined
        : current.prices?.find(({ hour }) => hour === picked);
    const direction = market?.direction ?? current.direction;
    const read = readHour(
        current.text,
        kind,
        rules.limits,
        direction === "balanced",
    );
    const problems: Partial<Record<HourField, InputProblem>> =
        "problems" in read ? read.problems : {};
    const charge = columns.find(({ id }) => id === picked)!.charge!;
    const netDraw =
        !countsConsumption(kind) && charges.some((c) => c.producedMwh < 0);
    const badRow =
        state.show === "own"
            ? -1
            : charges.findIndex((charge, index) => {
                  const hour =
                      state.show === "example" ? index + firstHour : index;
                  const balanced =
                      !current.typedPrices &&
                      current.prices?.find((row) => row.hour === hour)
                          ?.direction === "balanced";
                  return !!invalidPrice(charge, rules.limits, balanced);
              });
    const badField =
        badRow < 0 ? undefined : invalidPrice(charges[badRow]!, rules.limits);
    const canUsePrice =
        current.priced && !netDraw && state.requestedDay === undefined;
    const stale = current.priced && Object.keys(problems).length > 0;
    const priced = canUsePrice && !state.pending && !stale && !badField;
    const whole = state.show !== "sheet" || state.sheet!.hours.length === 24;
    return {
        ...state,
        day,
        loading:
            state.requestedDay !== undefined &&
            canPriceKupst(book, state.requestedDay, kind, faults),
        isExample:
            kind === "licensed" &&
            !faults &&
            (state.show === "example" ||
                (state.show === "sheet" && state.sheet!.sample)),
        rules,
        columns,
        picked,
        charge,
        charges,
        text: current.text,
        problems,
        typedPrices: current.typedPrices,
        badRow,
        badField,
        canUsePrice: canUsePrice && !stale && !badField,
        priced,
        netDraw,
        stale,
        label: hourLabel(state, picked),
        dayPrices: current.prices,
        examplePriceDay: examplePriceDay(state, current),
        sheetPriceSource:
            state.show === "sheet" ? (state.sheet!.priceSource ?? null) : null,
        direction,
        canOpenImbalance:
            whole && priced && !stale && !kind.startsWith("unlicensed"),
        total: Number(charges.reduce((sum, c) => sum + c.amount, 0).toFixed(9)),
        whole,
        // The sun is up between these hours on the longest day.
        hours:
            state.show === "sheet"
                ? columns.map(({ id }) => id)
                : hoursBetween(Math.min(5, picked), Math.max(20, picked)),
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
        priceTop: Math.max(
            rules.limits.priceCeiling.value,
            rules.limits.balancingPriceCeiling.value,
            scaleTop(charge.price, readyPrice),
        ),
    };
}

export function reduce(book: MarketRuleBook, state: State, action: Action) {
    const next = moved(book, state, action);
    if (["day", "open", "show", "case"].includes(action.type))
        next.requestedDay = undefined;
    const day = activeDay(next);
    if (!canPriceKupst(book, day, next.plant.kind, next.plant.faults))
        return { ...state, requestedDay: day };
    const frame = frameOf(book, next);
    const { energyTop, moneyTop, reach, priceTop } = state.frame;
    // A scale never changes under the finger or while a number is typed.
    if (action.type === "field")
        return { ...next, frame: { ...frame, energyTop, moneyTop } };
    if (action.type === "pull")
        return { ...next, frame: { ...frame, reach, priceTop } };
    return { ...next, frame };
}

export function startOf(
    book: MarketRuleBook,
    sample: State["sample"],
    today: string,
): State {
    const state: State = {
        show: "example",
        plant: { kind: "licensed", faults: false },
        today,
        sample,
        example: {
            cloud: { mode: "surprise", centre: noon },
            hour: noon,
            day: openedOn(book, today, sample.day),
            prices: sample.prices,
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
    const direction = params.get("direction");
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
        !canPriceKupst(book, day, kind, faults === "1" && kind === "licensed")
    )
        return null;
    let read = readHour(text, kind);
    if (
        "problems" in read &&
        Object.values(read.problems).includes("priceOutOfRange")
    )
        read = readHour(
            { ...text, dayAheadPrice: "0", systemMarginalPrice: "0" },
            kind,
        );
    if (!("hour" in read)) return null;
    return {
        type: "open",
        plant: { kind, faults: faults === "1" && kind === "licensed" },
        own: {
            day,
            hour: Number(hour),
            direction:
                direction === "deficit" ||
                direction === "surplus" ||
                direction === "balanced"
                    ? direction
                    : undefined,
            text,
            read: read.hour,
            priced: true,
            prices: null,
            typedPrices: true,
        },
    };
}

export function linkFields({ day, picked, plant, charge, direction }: View) {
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
        ...(direction && { direction }),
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
        direction: direction!,
        group: 0,
        linked: 0,
        plan: planMwh,
        soldMwh: planMwh,
        producedMwh,
        dayAheadPrice,
        systemMarginalPrice,
    };
}

export function samplePaste(prices: readonly MarketHour[] | null): string {
    const twoCol = Boolean(prices?.length);
    return Array.from({ length: 24 }, (_, h) => {
        const { planMwh, producedMwh } = exampleEnergy(h, {
            mode: "surprise",
            centre: noon,
        });
        return (twoCol ? [planMwh, producedMwh] : [planMwh, producedMwh, 0, 0])
            .map(formatInputNumber)
            .join("\t");
    }).join("\n");
}

export function selectedRow(hours: Hour[], rules: KupstRules) {
    const costs = hours.map((hour) => kupstOfHour(hour, rules).amount);
    const max = Math.max(...costs);
    if (max > 0) return costs.indexOf(max);
    return Math.max(
        0,
        hours.findIndex((hour) => hour.planMwh !== 0 || hour.producedMwh !== 0),
    );
}
