"use client";

import {
    createContext,
    use,
    useMemo,
    useReducer,
    useState,
    useSyncExternalStore,
    type Dispatch,
    type ReactNode,
} from "react";
import { plantDay } from "@/lib/format/time";
import type { MarketRule, MarketRuleBook } from "@/lib/market-rules";
import { expandPrices, type PriceRow } from "../load-prices";
import { useCaseFragment } from "../case-actions";
import {
    openLink,
    reduce,
    startOf,
    viewOf,
    type Action,
    type State,
    type View,
} from "./model";

type Case = {
    book: MarketRuleBook;
    view: View;
    act: Dispatch<Action>;
    // A link opens without walking there: the parts mount anew.
    opened: number;
};
const CaseContext = createContext<Case | null>(null);
export const useCase = () => use(CaseContext)!;

const noChanges = () => () => {};
const clockDay = () => plantDay("Europe/Istanbul");

export type Decision = [
    validFrom: string,
    values: Record<string, number>,
    validUntil: string | null,
    unit: MarketRule["unit"],
    sourceId: string,
    source: MarketRule["source"],
    article: string,
    terms: Pick<
        MarketRule,
        "market" | "formula" | "isFinal" | "also" | "underReview"
    > & {
        appliesTo?: string;
    },
];

function rulesFrom(decisions: Decision[]): MarketRuleBook {
    const rules: MarketRuleBook = {};
    for (const [
        validFrom,
        values,
        until,
        unit,
        sourceId,
        source,
        article,
        terms,
    ] of decisions) {
        for (const [id, value] of Object.entries(values)) {
            const rule: MarketRule = {
                validFrom,
                validUntil: until ?? undefined,
                unit,
                sourceId,
                source,
                article,
                appliesTo: id,
                ...terms,
                value,
            };
            rules[id] = [rule, ...(rules[id] ?? [])];
        }
    }
    return rules;
}

export function CaseProvider({
    decisions,
    day,
    today: servedDay,
    ready,
    children,
}: {
    decisions: Decision[];
    day: string;
    today: string;
    ready: Record<string, PriceRow[]>;
    children: ReactNode;
}) {
    const book = useMemo(() => rulesFrom(decisions), [decisions]);
    const [state, act] = useReducer(
        (before: State, action: Action) => reduce(book, before, action),
        null,
        () =>
            startOf(
                book,
                day,
                Object.fromEntries(
                    Object.entries(ready).map(([date, rows]) => [
                        date,
                        expandPrices(rows),
                    ]),
                ),
                servedDay,
            ),
    );
    // A page kept open or cached follows the reader's clock, not the server's.
    const today = useSyncExternalStore(noChanges, clockDay, () => servedDay);
    if (today !== state.today) act({ type: "today", day: today });
    const params = useCaseFragment();
    const [link, setLink] = useState({ params, opened: 0 });
    if (params && params !== link.params) {
        setLink({ params, opened: link.opened + 1 });
        const open = openLink(params, book, state);
        if (open) act(open);
    }
    return (
        <CaseContext
            value={{
                book,
                view: viewOf(book, state),
                act,
                opened: link.opened,
            }}
        >
            {children}
        </CaseContext>
    );
}
