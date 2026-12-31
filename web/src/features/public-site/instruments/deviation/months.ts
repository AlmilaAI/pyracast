import { useEffect, useReducer } from "react";
import {
    daysInMonth,
    fresh,
    freshnessMs,
    runningMonth,
    type ServedMarketMonth,
} from "@/lib/market-month";
import type { Energy } from "./input";
import { assumedPlant, type Plant } from "./model";

type Figures = {
    month: string;
    name: string;
    values: Map<number, Energy>;
    readCount: number;
};
export type OwnFigures = Figures & { plant: Plant };
// Why an entry waits: a fault, or a decimal mark only the user can confirm.
type Fault = { message: string };
type Question = { figures: Figures; separator: string };
type Issue = Fault | Question;
export type Outcome = { accepted: Figures } | { issue: Issue };

// Expiry is monotonic, so prices age at the same pace whichever month is open.
type VerifiedPrices = { market: ServedMarketMonth; expiresAt: number };
type Prices =
    | { status: "loading" }
    | { status: "failed" }
    | { status: "awaited" }
    | ({ status: "ready" } & VerifiedPrices);

// All that belongs to one month lives here only, so no other month can change it.
type MonthState = {
    own: OwnFigures | null;
    text: string;
    textIssue: Issue | null;
    fileIssue: Issue | null;
    downloadError: string | null;
    pick: { day: number; hour: number } | null;
    prices: Prices;
};

type State = {
    month: string;
    // The running month in Türkiye by the server's clock; a tab left open moves on with it.
    current: string;
    movedByFile: boolean;
    // The only file being read. Any later entry or change of month overtakes it.
    reading: File | null;
    months: Readonly<Record<string, MonthState>>;
};

type Action =
    | { type: "monthOpened"; month: string }
    | { type: "textChanged"; text: string; outcome: Outcome | null }
    | { type: "fileOpened"; file: File }
    | { type: "fileRead"; file: File; outcome: Outcome }
    | { type: "separatorConfirmed" }
    | { type: "figuresRemoved" }
    | { type: "plantChanged"; plant: Plant }
    | { type: "hourPicked"; day: number; hour: number }
    | { type: "download"; month: string; error: string | null }
    | ({ type: "pricesRead"; month: string } & VerifiedPrices)
    | {
          type: "pricesFailed";
          month: string;
          status: "failed" | "awaited";
      }
    | { type: "pricesRetried" };

const loading: Prices = { status: "loading" };
const untouched: MonthState = {
    own: null,
    text: "",
    textIssue: null,
    fileIssue: null,
    downloadError: null,
    pick: null,
    prices: loading,
};

const monthOf = (state: State, month: string) =>
    state.months[month] ?? untouched;

const isQuestion = (issue: Issue | null): issue is Question =>
    issue !== null && "separator" in issue;

// A question stays in sight until it is answered, also beside a later file's fault.
export const questionOf = ({ fileIssue, textIssue }: MonthState) =>
    [fileIssue, textIssue].find(isQuestion);

export function faultOf({ fileIssue, textIssue }: MonthState) {
    const latest = fileIssue ?? textIssue;
    return latest && "message" in latest ? latest.message : null;
}

function change(state: State, month: string, part: Partial<MonthState>): State {
    return {
        ...state,
        months: {
            ...state.months,
            [month]: { ...monthOf(state, month), ...part },
        },
    };
}

function open(state: State, month: string): State {
    const asked =
        month !== state.month &&
        ["failed", "awaited"].includes(monthOf(state, month).prices.status)
            ? change(state, month, { prices: loading })
            : state;
    return { ...asked, month, movedByFile: false, reading: null };
}

function accept(state: State, figures: Figures): State {
    const { month } = figures;
    const { own, prices } = monthOf(state, month);
    const accepted = change(state, month, {
        ...untouched,
        own: { ...figures, plant: own?.plant ?? assumedPlant },
        prices,
    });
    return { ...open(accepted, month), movedByFile: month !== state.month };
}

function reduce(state: State, action: Action): State {
    const { month } = state;
    const shown = monthOf(state, month);
    switch (action.type) {
        case "monthOpened":
            return open(state, action.month);
        case "textChanged": {
            const { text, outcome } = action;
            const accepted = outcome && "accepted" in outcome;
            const next = {
                ...change(state, month, {
                    text: accepted ? "" : text,
                    textIssue: accepted ? null : (outcome?.issue ?? null),
                    fileIssue: null,
                }),
                reading: null,
            };
            return accepted ? accept(next, outcome.accepted) : next;
        }
        case "fileOpened":
            return {
                ...change(state, month, { fileIssue: null }),
                reading: action.file,
            };
        case "fileRead":
            if (state.reading !== action.file) return state;
            return "accepted" in action.outcome
                ? accept(state, action.outcome.accepted)
                : {
                      ...change(state, month, {
                          fileIssue: action.outcome.issue,
                      }),
                      reading: null,
                  };
        case "separatorConfirmed": {
            const question = questionOf(shown);
            if (!question) return state;
            const settled =
                question === shown.fileIssue
                    ? { fileIssue: null }
                    : { text: "", textIssue: null, fileIssue: null };
            return accept(change(state, month, settled), question.figures);
        }
        case "figuresRemoved":
            return {
                ...change(state, month, {
                    ...untouched,
                    prices: shown.prices,
                }),
                reading: null,
            };
        case "plantChanged":
            return shown.own
                ? change(state, month, {
                      own: { ...shown.own, plant: action.plant },
                  })
                : state;
        case "hourPicked":
            return change(state, month, {
                pick: { day: action.day, hour: action.hour },
            });
        case "download":
            return change(state, action.month, { downloadError: action.error });
        case "pricesRead": {
            const running = runningMonth(new Date(action.market.servedAt));
            return {
                ...change(state, action.month, {
                    prices: {
                        status: "ready",
                        market: action.market,
                        expiresAt: action.expiresAt,
                    },
                }),
                current: running > state.current ? running : state.current,
            };
        }
        case "pricesFailed":
            // Verified prices stay with their date until newer ones arrive.
            return monthOf(state, action.month).prices.status === "ready"
                ? state
                : change(state, action.month, {
                      prices: { status: action.status },
                  });
        case "pricesRetried":
            return change(state, month, { prices: loading });
    }
}

// The server's clock tells the age, the monotonic clock counts from `since`; the device's date is not used.
function expiry(data: ServedMarketMonth, since: number) {
    const age = Date.parse(data.servedAt) - Date.parse(data.checked);
    return since + freshnessMs - Math.max(0, age);
}

class Awaited extends Error {}

async function readPrices(
    month: string,
    signal: AbortSignal,
): Promise<VerifiedPrices> {
    const requested = performance.now();
    const response = await fetch(`/market-month/${month}/`, {
        cache: "no-store",
        signal,
    });
    if (response.status === 404) {
        // Any other 404 is not this site's word on the month.
        const { awaited } = await response.json();
        if (awaited === month) throw new Awaited();
    }
    if (!response.ok) throw new Error("Prices unavailable");
    const data: ServedMarketMonth = await response.json();
    const expiresAt = expiry(data, requested);
    if (
        data.month !== month ||
        !fresh(data.checked, Date.parse(data.servedAt)) ||
        expiresAt <= performance.now() ||
        data.rows.length !== daysInMonth(month) * 24 ||
        !data.rules
    )
        throw new Error("Prices unusable");
    return { market: data, expiresAt };
}

export function useMonths(
    current: string,
    initialMonth: string,
    initialMarket: ServedMarketMonth | null,
) {
    const [state, dispatch] = useReducer(reduce, null, (): State => ({
        month: initialMonth,
        current,
        movedByFile: false,
        reading: null,
        months: initialMarket
            ? {
                  [initialMarket.month]: {
                      ...untouched,
                      prices: {
                          status: "ready",
                          market: initialMarket,
                          expiresAt: expiry(initialMarket, performance.now()),
                      },
                  },
              }
            : {},
    }));
    const { month } = state;
    const shown = monthOf(state, month);
    const { prices } = shown;

    useEffect(() => {
        if (prices.status === "failed" || prices.status === "awaited") return;
        const controller = new AbortController();
        const { signal } = controller;
        let timer: number | undefined;
        async function refresh() {
            try {
                const read = await readPrices(month, signal);
                if (!signal.aborted)
                    dispatch({ type: "pricesRead", month, ...read });
            } catch (error) {
                if (signal.aborted) return;
                const status = error instanceof Awaited ? "awaited" : "failed";
                dispatch({ type: "pricesFailed", month, status });
                if (prices.status === "ready")
                    timer = window.setTimeout(() => void refresh(), 60_000);
            }
        }
        const left =
            prices.status === "ready"
                ? prices.expiresAt - performance.now()
                : 0;
        if (left > 0) timer = window.setTimeout(() => void refresh(), left);
        else void refresh();
        return () => {
            controller.abort();
            window.clearTimeout(timer);
        };
    }, [month, prices]);

    return { state, shown, dispatch };
}
