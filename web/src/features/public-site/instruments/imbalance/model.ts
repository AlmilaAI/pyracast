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
import {
    imbalanceRequiredRuleIds,
    isIsoDay,
    ruleOn,
    type MarketRuleBook,
} from "@/lib/market-rules";
import { shiftDay } from "@/lib/format/time";
import {
    readImbalanceHour,
    type ImbalanceProblem,
    type ImbalanceText,
} from "@/features/public-site/imbalance-input";
import {
    formatInputNumber,
    readNumber,
} from "@/features/public-site/number-input";
import { hourlyDays, noon } from "../day-range";
import { hourSpan } from "../gates";
import type { MarketHour } from "../market-days";
import { scaleTop } from "../money-scale";

type ReadyPrices = Readonly<Record<string, MarketHour[]>>;

export type Plant = { kind: PlantKind; faults: boolean; inGroup: boolean };
type Prices = Pick<ImbalanceText, "dayAheadPrice" | "systemMarginalPrice">;
type Moment = {
    day: string;
    hour: number;
    prices: Prices;
    direction?: SystemDirection;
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
type Shown = { moment: Moment; ruleYear?: number | "today" };
export type State = Entries & {
    requestedDay?: string;
    ready: ReadyPrices;
    own: Shown | null;
    today: string;
    // The year whose rules price the hour; empty means the hour's own.
    // "today" is the opening page, which follows the reader's clock.
    ruleYear?: number | "today";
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
    | { type: "requestDay"; day: string }
    | { type: "ready"; day: string }
    | { type: "own" }
    | { type: "rules"; year: number }
    | { type: "today"; day: string }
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
    | ({ type: "open"; ruleYear?: number } & Omit<Entries, "corrected">);

const sells = ({ kind }: Plant) => !kind.startsWith("unlicensed");

const isPrice = (field: Field): field is keyof Prices =>
    field === "dayAheadPrice" || field === "systemMarginalPrice";

function directionOf({
    dayAheadPrice,
    systemMarginalPrice,
}: Record<keyof Prices, number>): SystemDirection | undefined {
    if (systemMarginalPrice !== dayAheadPrice)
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
        moment.direction === "balanced",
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
                // The rulers still need a scale while the direction is undecided.
                direction:
                    moment.direction ?? directionOf(values) ?? "balanced",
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

// The page opens on today's rules, or on the last ones that priced a whole hour.
function openingDay(book: MarketRuleBook, today: string) {
    const quarter = ruleOn(book, "balancing.quarterHour", today)?.validFrom;
    return [today, quarter && shiftDay(quarter, -1)].find(
        (day): day is string => !!day && canPriceImbalance(book, day),
    );
}

const yearOf = (day: string) => Number(day.slice(0, 4));

// The hour's own year keeps the hour's day. Another year is stood for by today,
// or by its day nearest today.
function dayFor(year: number, today: string, hourDay: string) {
    if (year === yearOf(hourDay)) return hourDay;
    const now = yearOf(today);
    if (year === now) return today;
    return `${year}-${year > now ? "01-01" : "12-31"}`;
}

function chosenYear(
    book: MarketRuleBook,
    { ruleYear, today, moment }: State,
): number {
    if (ruleYear !== "today") return ruleYear ?? yearOf(moment.day);
    return yearOf(openingDay(book, today) ?? moment.day);
}

const ruleDateOf = (book: MarketRuleBook, state: State) =>
    dayFor(chosenYear(book, state), state.today, state.moment.day);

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

function frameOf(book: MarketRuleBook, state: State): Frame {
    const { plant, read } = state;
    const day = ruleDateOf(book, state);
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
        const { settlement, charge } = settle(book, day, plant, {
            ...hour,
            producedMwh: at,
        });
        return [
            ...(sells(plant) && settlement.netLoss !== null
                ? [settlement.netLoss]
                : []),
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
        direction: row?.direction,
        known,
        mine,
    };
}

function withField(state: State, field: Field, value: string): State {
    if (isPrice(field)) {
        const { moment } = state;
        return {
            ...state,
            moment: {
                ...moment,
                prices: { ...moment.prices, [field]: value },
                direction: undefined,
                known: null,
                mine: true,
            },
        };
    }
    const energies = { ...state.energies, [field]: value };
    const corrected = { ...state.corrected };
    if (field === "soldMwh") delete corrected.sale;
    if (field === "planMwh") delete corrected.plan;
    return { ...state, energies, corrected };
}

// Leaves the reader's own hour within reach when another one is shown.
function show(state: State, { moment, ruleYear }: Shown): State {
    return {
        ...state,
        moment,
        ruleYear,
        own: state.moment.mine
            ? { moment: state.moment, ruleYear: state.ruleYear }
            : state.own,
        corrected: {},
    };
}

function moved(state: State, action: Action): State {
    const { moment } = state;
    switch (action.type) {
        case "requestDay":
            return { ...state, requestedDay: action.day };
        case "field":
            return withField(state, action.field, action.value);
        case "pull":
            return withField(
                state,
                action.field,
                formatInputNumber(
                    action.field === "systemMarginalPrice"
                        ? action.value
                        : Number(action.value.toFixed(2)),
                ),
            );
        case "ready":
            return show(state, {
                moment: momentOf(
                    action.day,
                    noon,
                    state.ready[action.day]!,
                    false,
                ),
            });
        case "own":
            return state.own ? show(state, state.own) : state;
        case "rules":
            return { ...state, ruleYear: action.year };
        case "today":
            return { ...state, today: action.day };
        case "hour": {
            const { hour } = action;
            return {
                ...state,
                moment: moment.known
                    ? momentOf(moment.day, hour, moment.known, true)
                    : { ...moment, hour, mine: true, direction: undefined },
            };
        }
        case "day": {
            const { day, prices, hour } = action;
            if (hour !== undefined)
                return show(state, {
                    moment: momentOf(day, hour, prices, false),
                });
            const hours = prices?.map((row) => row.hour) ?? [moment.hour];
            const nearest = Math.min(
                Math.max(moment.hour, hours[0]!),
                hours.at(-1)!,
            );
            return {
                ...state,
                ruleYear: undefined,
                moment: momentOf(day, nearest, prices, true),
            };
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
            const { energies, moment, plant, ruleYear } = action;
            return { ...show(state, { moment, ruleYear }), energies, plant };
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
    if (
        action.type === "day" &&
        action.hour === undefined &&
        action.day !== state.requestedDay
    )
        return state;
    const next = moved(state, action);
    const { reading } = readTexts(next, rulesAt(book, ruleDateOf(book, next))!);
    const read = {
        ...next,
        requestedDay: ["day", "open", "own", "ready"].includes(action.type)
            ? undefined
            : next.requestedDay,
        read: reading ?? state.read,
    };
    // A scale never changes under the finger or while a number is typed.
    return action.type === "field" || action.type === "pull"
        ? read
        : { ...read, frame: frameOf(book, read) };
}

export function startOf(
    book: MarketRuleBook,
    id: string,
    ready: ReadyPrices,
    today: string,
): State {
    const entries: Entries = {
        energies: { soldMwh: "10", producedMwh: "8", planMwh: null },
        corrected: {},
        moment: momentOf(id, noon, ready[id]!, false),
        plant: { kind: "licensed", faults: false, inGroup: false },
    };
    const state: State = {
        ...entries,
        ready,
        own: null,
        today,
        ruleYear: "today",
        read: readTexts(entries, rulesAt(book, id)!).reading!,
        frame: { low: 0, high: 1, moneyTop: 1 },
    };
    return { ...state, frame: frameOf(book, state) };
}

const hoursBetween = (from: number, to: number) =>
    Array.from({ length: to - from + 1 }, (_, index) => from + index);

export type View = ReturnType<typeof viewOf>;

function isExample(
    { moment, plant }: State,
    texts: ReturnType<typeof textsOf>,
) {
    return (
        !!moment.known &&
        plant.kind === "licensed" &&
        !plant.faults &&
        !plant.inGroup &&
        texts.soldMwh === "10" &&
        texts.planMwh === "10" &&
        texts.producedMwh === "8"
    );
}

// While the stepped formula is provisional, the plain text may still apply.
function plainRules(rules: ImbalanceRules): ImbalanceRules | undefined {
    const { formula } = rules;
    if (formula.formula !== "stepped" || formula.isFinal !== false) return;
    return {
        ...rules,
        lowPriceThreshold: undefined,
        lowPriceBase: undefined,
        ceilingStep: undefined,
    };
}

const differs = (a: number | null, b: number | null) =>
    a === null || b === null
        ? a !== b
        : Math.round(a * 100) !== Math.round(b * 100);

const sum = (a: number | null, b: number | null) =>
    a === null || b === null ? null : Number((a + b).toFixed(9));

function billAt(
    book: MarketRuleBook,
    day: string,
    plant: Plant,
    hour: Hour,
    { loss: lossKnown, cost: costKnown }: { loss: boolean; cost: boolean },
) {
    const result = settle(book, day, plant, hour);
    const { settlement, charge, rules } = result;
    const loss = lossKnown && sells(plant) ? settlement.netLoss : null;
    const cost = costKnown && charge ? charge.amount : null;
    // What a group member pays on the group's behalf is not the plant's bill.
    const totalOf = (loss: number | null) =>
        settlement.inGroup ? null : sum(loss, cost);
    const total = totalOf(loss);
    const plain = lossKnown && sells(plant) ? plainRules(rules) : undefined;
    const plainLoss = plain ? imbalanceOfHour(hour, plain).netLoss : null;
    // The other official reading, only where it changes the money.
    const other =
        plain && differs(loss, plainLoss)
            ? { loss: plainLoss, total: totalOf(plainLoss), rules: plain }
            : null;
    // The one figure that stands for this bill on a button.
    const amountOf = (loss: number | null, total: number | null) =>
        !sells(plant) ? cost : settlement.inGroup ? loss : total;
    return {
        ...result,
        loss,
        cost,
        total,
        other,
        amount: amountOf(loss, total),
        otherAmount: other && amountOf(other.loss, other.total),
    };
}

// Every year that has an hour to price.
function pricedYears(book: MarketRuleBook, today: string) {
    const { start, end } = hourlyDays(book, imbalanceRequiredRuleIds);
    const first = yearOf(start);
    const last = end ? yearOf(end) : yearOf(today) + 1;
    return Array.from(
        { length: last - first + 1 },
        (_, index) => first + index,
    );
}

function ruleChoices(book: MarketRuleBook, state: State) {
    const { today, plant, moment, requestedDay } = state;
    const chosen = chosenYear(book, state);
    return pricedYears(book, today).flatMap((year) => {
        const day = dayFor(year, today, moment.day);
        if (!canPriceImbalance(book, day)) return [];
        const { reading, problems } = readTexts(state, rulesAt(book, day)!);
        const unpriceable =
            [problems.dayAheadPrice, problems.systemMarginalPrice].includes(
                "priceOutOfRange",
            ) ||
            (!sells(plant) && !kupstRules(book, plant.kind, plant.faults, day));
        const stays = year === chosen || year === yearOf(moment.day);
        if (unpriceable && !stays) return [];
        const known = requestedDay === undefined && !!reading?.priced;
        const bill =
            reading &&
            billAt(book, day, plant, reading.hour, {
                loss:
                    known &&
                    (!!moment.direction ||
                        reading.hour.dayAheadPrice !==
                            reading.hour.systemMarginalPrice),
                cost: known,
            });
        return [
            {
                year,
                pressed: year === chosen,
                amount: bill ? bill.amount : null,
                otherAmount: bill ? bill.otherAmount : null,
                differs: !!bill?.other,
            },
        ];
    });
}

export function viewOf(book: MarketRuleBook, state: State) {
    const { moment, read, plant, frame, own, corrected } = state;
    const { day, hour, known, mine } = moment;
    const ruleDate = ruleDateOf(book, state);
    const { problems, reading: valid } = readTexts(
        state,
        rulesAt(book, ruleDate)!,
    );
    const reading = state.requestedDay === undefined ? valid : undefined;
    const ptf = readNumber(moment.prices.dayAheadPrice);
    const smf = readNumber(moment.prices.systemMarginalPrice);
    const equal =
        !known && "value" in ptf && "value" in smf && ptf.value === smf.value;
    const needsDirection = equal && !moment.direction;
    const priced = !!reading?.priced && !needsDirection;
    const bill = billAt(book, ruleDate, plant, read.hour, {
        loss: priced,
        cost: !!reading?.priced,
    });
    const seller = sells(plant);
    const texts = textsOf(state);
    const unit = perUnit(read.hour, bill.rules);
    const plain = plainRules(bill.rules);
    const otherUnit = plain && perUnit(read.hour, plain);
    return {
        ...bill,
        example: isExample(state, texts),
        equal,
        needsDirection,
        direction: moment.direction ?? read.hour.direction,
        day,
        ruleDate,
        choices: ruleChoices(book, state),
        requestedDay: state.requestedDay,
        hour,
        label: hourSpan(hour),
        // The sun is up between these hours on the longest day.
        hours: known
            ? known.map((row) => row.hour)
            : hoursBetween(Math.min(5, hour), Math.max(20, hour)),
        texts,
        problems,
        stale: !reading,
        priced,
        known: !!known,
        read: read.hour,
        plant,
        seller,
        frame,
        corrected,
        unit,
        otherUnit,
        // Which shown figures the two 2027 texts disagree on, at the kuruş.
        unconfirmed: {
            hour: !!bill.other,
            short: !!otherUnit && differs(unit.short, otherUnit.short),
            long: !!otherUnit && differs(unit.long, otherUnit.long),
        },
        shown: mine ? ("own" as const) : hour === noon ? day : null,
        hasOwn: mine || !!own,
    };
}

export function openLink(
    params: URLSearchParams,
    book: MarketRuleBook,
    { ready, today }: State,
): Extract<Action, { type: "open" }> | null {
    const text = (name: string) => params.get(name) ?? "";
    const kind = plantKinds.find((known) => known === text("plant"));
    const direction = systemDirections.find((d) => d === text("direction"));
    const day = text("day");
    if (
        !kind ||
        !direction ||
        !["faults", "group", "linked"].every((name) =>
            /^[01]$/.test(text(name)),
        ) ||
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
    const real =
        ready[day] && hour === noon && momentOf(day, hour, ready[day], false);
    const same =
        real &&
        real.direction === direction &&
        real.prices.dayAheadPrice === prices.dayAheadPrice &&
        real.prices.systemMarginalPrice === prices.systemMarginalPrice;
    // A link without a rule year follows the hour's own, as older links do.
    // An older rule day counts by its year.
    const ruleDay = params.get("ruleDay");
    const asked = params.get("ruleYear") ?? ruleDay?.slice(0, 4);
    const ruleYear = asked === undefined ? undefined : Number(asked);
    const ruleDate = dayFor(ruleYear ?? yearOf(day), today, day);
    if (
        (ruleDay !== null && !isIsoDay(ruleDay)) ||
        !canPriceImbalance(book, ruleDate)
    )
        return null;
    const open = {
        type: "open",
        ruleYear,
        energies: {
            soldMwh: text("soldMwh"),
            producedMwh: text("producedMwh"),
            planMwh: text("plan"),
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
    const { reading, problems } = readTexts(
        { ...open, corrected: {} },
        rulesAt(book, ruleDate)!,
    );
    return reading?.priced ||
        Object.values(problems).includes("priceOutOfRange")
        ? open
        : null;
}

export function linkFields({ day, ruleDate, hour, plant, texts, read }: View) {
    return {
        ...texts,
        day,
        ...(yearOf(ruleDate) === yearOf(day)
            ? {}
            : { ruleYear: yearOf(ruleDate) }),
        hour,
        direction: read.direction,
        plant: plant.kind,
        plan: texts.planMwh,
        linked: 0,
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
