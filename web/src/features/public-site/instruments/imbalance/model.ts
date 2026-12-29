import { decimal } from "@/lib/content/figures";
import {
    canPriceImbalance,
    imbalanceOfHour,
    imbalanceRules,
    systemDirections,
    type ImbalanceHour,
    type ImbalanceRules,
    type SystemDirection,
} from "@/lib/imbalance";
import {
    kupstOfHour,
    kupstRules,
    plantKinds,
    type PlantKind,
} from "@/lib/kupst";
import { isIsoDay, type MarketRuleBook } from "@/lib/market-rules";
import {
    readImbalanceHour,
    type ImbalanceProblem,
    type ImbalanceText,
} from "@/features/public-site/imbalance-input";
import {
    formatInputNumber,
    readNumber,
} from "@/features/public-site/number-input";
import { hourSpan } from "../gates";
import type { MarketHour } from "../market-days";
import { scaleTop } from "../money-scale";

export const noon = 12;
export const readyDays = [
    { id: "2026-12-10", label: "10 Aralık\neksik pahalı" },
    { id: "2026-12-13", label: "13 Aralık\nfazla pahalı" },
    { id: "2026-12-20", label: "20 Aralık\nfiyat 0 TL" },
] as const;
type ReadyDay = (typeof readyDays)[number]["id"];
export type ReadyPrices = Readonly<Record<ReadyDay, MarketHour[]>>;

export type Plant = { kind: PlantKind; faults: boolean; inGroup: boolean };
type Prices = Pick<ImbalanceText, "dayAheadPrice" | "systemMarginalPrice">;
type Moment = {
    day: string;
    hour: number;
    prices: Prices;
    // Used only while the two prices are equal; otherwise they tell it.
    direction: SystemDirection;
    // The day's real prices, until the reader types one.
    known: MarketHour[] | null;
    mine: boolean;
};
// `planMwh` is null while the plan is the sale.
type Energies = Pick<ImbalanceText, "soldMwh" | "producedMwh"> & {
    planMwh: string | null;
};
export type Correction = "sale" | "plan";
type Field = keyof ImbalanceText | "planMwh";
type Hour = ImbalanceHour & { planMwh: number };
type Reading = { hour: Hour; contract: number; priced: boolean };
type Frame = { low: number; high: number; moneyTop: number };
type Entries = {
    energies: Energies;
    corrected: Partial<Record<Correction, string>>;
    moment: Moment;
    plant: Plant;
};
export type State = Entries & {
    ready: ReadyPrices;
    own: Moment | null;
    day2026: string;
    known2026: MarketHour[] | null;
    read: Reading;
    frame: Frame;
};
export type Action =
    | { type: "field"; field: Field; value: string }
    | {
          type: "pull";
          field: "producedMwh" | "systemMarginalPrice";
          value: number;
      }
    | { type: "settle" }
    | { type: "ready"; day: ReadyDay }
    | { type: "own" }
    | { type: "ruleYear"; year: 2026 | 2027 }
    | { type: "hour"; hour: number }
    | {
          type: "day";
          day: string;
          prices: MarketHour[] | null;
          hour?: number;
      }
    | { type: "direction"; direction: SystemDirection }
    | { type: "correct"; what: Correction }
    | { type: "plant"; plant: Plant }
    | ({ type: "open"; day2026?: string } & Omit<Entries, "corrected">);

const sells = ({ kind }: Plant) => !kind.startsWith("unlicensed");

const isPrice = (field: Field): field is keyof Prices =>
    field === "dayAheadPrice" || field === "systemMarginalPrice";

function directionOf(
    { dayAheadPrice, systemMarginalPrice }: Record<keyof Prices, number>,
    atEqualPrices: SystemDirection,
) {
    if (systemMarginalPrice === dayAheadPrice) return atEqualPrices;
    return systemMarginalPrice > dayAheadPrice ? "deficit" : "surplus";
}

function textsOf({ energies, corrected, moment, plant }: Entries) {
    const plan = energies.planMwh ?? energies.soldMwh;
    return {
        soldMwh: sells(plant) ? (corrected.sale ?? energies.soldMwh) : plan,
        planMwh: corrected.plan ?? plan,
        producedMwh: energies.producedMwh,
        ...moment.prices,
    };
}

type Problems = Partial<
    Record<Field, ImbalanceProblem | "negativePlan" | "negativeProduction">
>;

function readTexts(
    entries: Entries,
    rules: ImbalanceRules,
): { reading?: Reading; problems: Problems } {
    const texts = textsOf(entries);
    const { moment, energies, plant } = entries;
    const seller = sells(plant);
    const { dayAheadPrice, systemMarginalPrice } = moment.prices;
    const priced = !!(dayAheadPrice || systemMarginalPrice);
    const input = readImbalanceHour(
        priced
            ? texts
            : { ...texts, dayAheadPrice: "0", systemMarginalPrice: "0" },
        rules,
    );
    const plan = readNumber(texts.planMwh);
    const problems: Problems = "problems" in input ? input.problems : {};
    if (!priced)
        problems.dayAheadPrice = problems.systemMarginalPrice = "missing";
    if ("problem" in plan) problems.planMwh = plan.problem;
    else if (plan.value < 0) problems.planMwh = "negativePlan";
    // Decision 14907, article 1(3): an unlicensed plant has no net production.
    if (
        plant.kind !== "licensed" &&
        plant.kind !== "storage" &&
        "values" in input &&
        input.values.producedMwh < 0
    )
        problems.producedMwh = "negativeProduction";
    if (
        "problems" in input ||
        "problem" in plan ||
        problems.planMwh ||
        problems.producedMwh
    )
        return { problems };
    const contract = readNumber(
        (!seller && energies.planMwh) || energies.soldMwh,
    );
    const { values } = input;
    return {
        problems,
        reading: {
            hour: {
                ...values,
                direction: directionOf(values, moment.direction),
                inGroup: seller && plant.inGroup,
                planMwh: plan.value,
            },
            contract: "value" in contract ? contract.value : values.soldMwh,
            priced,
        },
    };
}

const rulesAt = (book: MarketRuleBook, day: string) =>
    imbalanceRules(book, "balanced", day);

function settle(
    book: MarketRuleBook,
    day: string,
    { kind, faults }: Plant,
    hour: Hour,
) {
    // Every accepted date lies inside the span of the rules.
    const rules = imbalanceRules(book, hour.direction, day)!;
    const deviation = kupstRules(book, kind, faults, day);
    return {
        rules,
        deviation,
        settlement: imbalanceOfHour(hour, rules),
        charge: deviation && kupstOfHour(hour, deviation),
    };
}

// What one missing and one surplus MWh of this hour would lose.
export function perUnit(hour: ImbalanceHour, rules: ImbalanceRules) {
    const one = (producedMwh: number) =>
        imbalanceOfHour(
            { ...hour, producedMwh, soldMwh: 1, inGroup: false },
            rules,
        ).netLoss;
    return { short: one(0), long: one(2) };
}

const readyReach = 0.3;
const readyMoneyPerMwh = 600;

function frameOf(book: MarketRuleBook, { moment, plant, read }: State): Frame {
    const { hour, contract } = read;
    const { soldMwh, planMwh, producedMwh } = hour;
    const size = Math.max(contract, planMwh) || 1;
    const furthest = Math.max(
        ...[soldMwh, planMwh, producedMwh].map((mwh) =>
            Math.abs(mwh - contract),
        ),
    );
    const usual = readyReach * size;
    const reach = furthest <= usual ? usual : furthest * 1.15;
    const low =
        producedMwh < 0 ? contract - reach : Math.max(0, contract - reach);
    const high = contract + reach;
    const costs = [low, high, producedMwh].flatMap((at) => {
        const { settlement, charge } = settle(book, moment.day, plant, {
            ...hour,
            producedMwh: at,
        });
        return [
            sells(plant) ? settlement.netLoss : 0,
            charge ? charge.amount : 0,
        ];
    });
    return {
        low,
        high,
        moneyTop: scaleTop(
            Math.max(...costs),
            scaleTop(readyMoneyPerMwh * size, 0),
        ),
    };
}

const priceTexts = (row: MarketHour | undefined): Prices => ({
    dayAheadPrice: row ? formatInputNumber(row.dayAheadPrice) : "",
    systemMarginalPrice: row ? formatInputNumber(row.systemMarginalPrice) : "",
});

function momentOf(
    day: string,
    hour: number,
    known: MarketHour[] | null,
    mine: boolean,
): Moment {
    const row = known?.find((row) => row.hour === hour);
    return {
        day,
        hour,
        prices: priceTexts(row),
        direction: row?.direction ?? "balanced",
        known,
        mine,
    };
}

function withField(state: State, field: Field, value: string): State {
    if (isPrice(field)) {
        const { moment } = state;
        return {
            ...state,
            known2026: null,
            moment: {
                ...moment,
                prices: { ...moment.prices, [field]: value },
                known: null,
                mine: true,
            },
        };
    }
    const energies = { ...state.energies, [field]: value };
    const corrected = { ...state.corrected };
    if (field === "soldMwh") delete corrected.sale;
    if (field === "planMwh") {
        delete corrected.plan;
        if (sells(state.plant) && value === energies.soldMwh)
            energies.planMwh = null;
    }
    return { ...state, energies, corrected };
}

// Leaves the reader's own hour within reach when another one is shown.
const show = (state: State, moment: Moment): State => ({
    ...state,
    moment,
    own: state.moment.mine ? state.moment : state.own,
    corrected: {},
});

function moved(state: State, action: Action): State {
    const { moment } = state;
    switch (action.type) {
        case "field":
            return withField(state, action.field, action.value);
        case "pull":
            return withField(
                state,
                action.field,
                formatInputNumber(Number(action.value.toFixed(2))),
            );
        case "ready":
            return show(
                state,
                momentOf(action.day, noon, state.ready[action.day], false),
            );
        case "own":
            return state.own ? show(state, state.own) : state;
        case "ruleYear": {
            const to2027 = action.year === 2027;
            const day = to2027 ? "2027-01-01" : state.day2026;
            return moment.day === day
                ? state
                : {
                      ...state,
                      moment: {
                          ...moment,
                          day,
                          known: to2027 ? null : state.known2026,
                          mine: true,
                      },
                  };
        }
        case "hour": {
            const { hour } = action;
            return {
                ...state,
                moment: moment.known
                    ? momentOf(moment.day, hour, moment.known, true)
                    : { ...moment, hour, mine: true },
            };
        }
        case "day": {
            const { day, prices, hour } = action;
            if (hour !== undefined)
                return show(state, momentOf(day, hour, prices, false));
            const hours = prices?.map((row) => row.hour) ?? [moment.hour];
            const nearest = Math.min(
                Math.max(moment.hour, hours[0]!),
                hours.at(-1)!,
            );
            return { ...state, moment: momentOf(day, nearest, prices, true) };
        }
        case "direction":
            return {
                ...state,
                moment: { ...moment, direction: action.direction, mine: true },
            };
        case "correct": {
            const { [action.what]: done, ...others } = state.corrected;
            return {
                ...state,
                corrected:
                    done === undefined
                        ? {
                              ...others,
                              [action.what]: state.energies.producedMwh,
                          }
                        : others,
            };
        }
        case "plant":
            return { ...state, plant: action.plant, corrected: {} };
        case "open": {
            const { energies, moment, plant, day2026 } = action;
            return {
                ...show(state, moment),
                energies,
                plant,
                day2026: day2026 ?? state.day2026,
                known2026:
                    moment.day >= "2026-01-01" && moment.day < "2027-01-01"
                        ? moment.known
                        : null,
            };
        }
        case "settle":
            return state;
    }
}

export function reduce(
    book: MarketRuleBook,
    state: State,
    action: Action,
): State {
    const next = moved(state, action);
    const in2026 =
        next.moment.day >= "2026-01-01" && next.moment.day < "2027-01-01";
    const day2026 = in2026 ? next.moment.day : next.day2026;
    const known2026 = in2026 ? next.moment.known : next.known2026;
    const { reading } = readTexts(next, rulesAt(book, next.moment.day)!);
    const read = { ...next, day2026, known2026, read: reading ?? state.read };
    // A scale never changes under the finger or while a number is typed.
    return action.type === "field" || action.type === "pull"
        ? read
        : { ...read, frame: frameOf(book, read) };
}

export function startOf(book: MarketRuleBook, ready: ReadyPrices): State {
    const [{ id }] = readyDays;
    const entries: Entries = {
        energies: { soldMwh: "10", producedMwh: "8", planMwh: null },
        corrected: {},
        moment: momentOf(id, noon, ready[id], false),
        plant: { kind: "licensed", faults: false, inGroup: false },
    };
    const state: State = {
        ...entries,
        ready,
        own: null,
        day2026: id,
        known2026: ready[id],
        read: readTexts(entries, rulesAt(book, id)!).reading!,
        frame: { low: 0, high: 1, moneyTop: 1 },
    };
    return { ...state, frame: frameOf(book, state) };
}

const hoursBetween = (from: number, to: number) =>
    Array.from({ length: to - from + 1 }, (_, index) => from + index);

export type View = ReturnType<typeof viewOf>;

export function viewOf(book: MarketRuleBook, state: State) {
    const { moment, read, plant, frame, own, corrected } = state;
    const { day, hour, known, mine } = moment;
    const { problems, reading } = readTexts(state, rulesAt(book, day)!);
    const { priced } = read;
    const result = settle(book, day, plant, read.hour);
    const seller = sells(plant);
    const { settlement, charge } = result;
    const loss = priced && seller ? settlement.netLoss : null;
    const cost = priced && charge ? charge.amount : null;
    const total =
        loss === null || cost === null || settlement.inGroup
            ? null
            : Number((loss + cost).toFixed(9));
    const is2027 = day >= "2027-01-01";
    const comparable = is2027 || day >= "2026-01-01";
    const otherDay = is2027 ? state.day2026 : "2027-01-01";
    const otherRules = comparable ? rulesAt(book, otherDay) : undefined;
    const inBounds = (r: ImbalanceRules) =>
        read.hour.dayAheadPrice >= r.priceFloor.value &&
        read.hour.dayAheadPrice <= r.priceCeiling.value &&
        read.hour.systemMarginalPrice >= r.priceFloor.value &&
        read.hour.systemMarginalPrice <= r.priceCeiling.value;
    const billed = (r: ReturnType<typeof settle>) =>
        !seller
            ? (r.charge?.amount ?? null)
            : r.settlement.netLoss +
              (r.settlement.inGroup ? 0 : (r.charge?.amount ?? 0));
    const other =
        comparable &&
        priced &&
        !Object.keys(problems).length &&
        otherRules &&
        inBounds(otherRules) &&
        canPriceImbalance(book, "2027-01-01") &&
        canPriceImbalance(book, otherDay)
            ? billed(settle(book, otherDay, plant, read.hour))
            : null;
    const now = priced ? billed(result) : null;
    const yearDelta =
        now !== null && other !== null
            ? Number((is2027 ? now - other : other - now).toFixed(9))
            : null;
    return {
        ...result,
        day,
        day2026: state.day2026,
        is2027,
        yearDelta,
        hour,
        label: hourSpan(hour),
        // The sun is up between these hours on the longest day.
        hours: known
            ? known.map((row) => row.hour)
            : hoursBetween(Math.min(5, hour), Math.max(20, hour)),
        texts: textsOf(state),
        problems,
        // The last figures that could be read stay on screen while one is typed.
        stale: !reading,
        priced,
        known: !!known,
        read: read.hour,
        plant,
        seller,
        frame,
        corrected,
        unit: perUnit(read.hour, result.rules),
        loss,
        cost,
        // What a group member pays on the group's behalf is not the plant's bill.
        total,
        shown: mine
            ? ("own" as const)
            : hour === noon
              ? (readyDays.find(({ id }) => id === day)?.id ?? null)
              : null,
        hasOwn: mine || !!own,
    };
}

const flag = /^[01]$/;

export function openLink(
    params: URLSearchParams,
    book: MarketRuleBook,
    { ready }: State,
): Extract<Action, { type: "open" }> | null {
    const text = (name: string) => params.get(name) ?? "";
    const kind = plantKinds.find((known) => known === text("plant"));
    const direction = systemDirections.find((d) => d === text("direction"));
    const day = text("day");
    if (
        !kind ||
        !direction ||
        !["faults", "group", "linked"].every((name) => flag.test(text(name))) ||
        !/^(\d|1\d|2[0-3])$/.test(text("hour")) ||
        !isIsoDay(day) ||
        !canPriceImbalance(book, day)
    )
        return null;
    const prices = {
        dayAheadPrice: text("dayAheadPrice"),
        systemMarginalPrice: text("systemMarginalPrice"),
    };
    const hour = Number(text("hour"));
    const example = readyDays.find(({ id }) => id === day);
    const real =
        example &&
        hour === noon &&
        momentOf(day, hour, ready[example.id], false);
    const same =
        real &&
        real.prices.dayAheadPrice === prices.dayAheadPrice &&
        real.prices.systemMarginalPrice === prices.systemMarginalPrice;
    const compare = text("compareDay");
    const validCompare =
        isIsoDay(compare) &&
        compare >= "2026-01-01" &&
        compare < "2027-01-01" &&
        canPriceImbalance(book, compare)
            ? compare
            : undefined;
    const open = {
        type: "open",
        day2026: validCompare,
        energies: {
            soldMwh: text("soldMwh"),
            producedMwh: text("producedMwh"),
            planMwh:
                text("linked") === "1" && !kind.startsWith("unlicensed")
                    ? null
                    : text("plan"),
        },
        moment: same
            ? real
            : { day, hour, prices, direction, known: null, mine: true },
        plant: {
            kind,
            faults: text("faults") === "1" && kind === "licensed",
            inGroup: text("group") === "1",
        },
    } as const;
    const { reading } = readTexts(
        { ...open, corrected: {} },
        rulesAt(book, day)!,
    );
    return reading?.priced ? open : null;
}

export function linkFields({
    day,
    day2026,
    is2027,
    hour,
    plant,
    texts,
    read,
}: View) {
    return {
        ...texts,
        day,
        ...(is2027 && day2026 !== readyDays[0].id
            ? { compareDay: day2026 }
            : {}),
        hour,
        direction: read.direction,
        plant: plant.kind,
        plan: texts.planMwh,
        linked: Number(texts.planMwh === texts.soldMwh),
        group: Number(plant.inGroup),
        faults: Number(plant.faults),
    };
}

const vowels = ["a", "e", "ye", "e", "e", "e", "ya", "ye", "e", "a"];
const tens = ["a", "a", "ye", "a", "a", "ye", "a", "e", "e", "a"];

// The figure with the Turkish ending for "to": 8'e, 7,3'e, 20'ye, 100'e.
export function toward(value: number) {
    const text = decimal(value);
    const [last, before] = [...text.replace(/\D/g, "")].reverse().map(Number);
    if (last || text.includes(",") || before === undefined)
        return `${text}'${vowels[last!]}`;
    return `${text}'${before ? tens[before] : "e"}`;
}
