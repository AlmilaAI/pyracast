"use client";

import {
    createContext,
    use,
    useMemo,
    useReducer,
    useState,
    type Dispatch,
    type ReactNode,
} from "react";
import type { MarketRule, MarketRuleBook } from "@/lib/market-rules";
import { useCaseFragment } from "../case-actions";
import {
    openLink,
    reduce,
    startOf,
    viewOf,
    type Action,
    type ReadyPrices,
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

export type Decision = {
    common: Omit<MarketRule, "value" | "appliesTo"> & { appliesTo?: string };
    values: Record<string, number>;
};

function rulesFrom(decisions: Decision[]): MarketRuleBook {
    const rules: MarketRuleBook = {};
    for (const { common, values } of decisions.toReversed()) {
        for (const [id, value] of Object.entries(values)) {
            const rule = { appliesTo: id, ...common, value };
            rules[id] = [rule, ...(rules[id] ?? [])];
        }
    }
    return rules;
}

export function CaseProvider({
    decisions,
    day,
    ready,
    children,
}: {
    decisions: Decision[];
    day: string;
    ready: ReadyPrices;
    children: ReactNode;
}) {
    const book = useMemo(() => rulesFrom(decisions), [decisions]);
    const [state, act] = useReducer(
        (before: State, action: Action) => reduce(book, before, action),
        null,
        () => startOf(book, day, ready),
    );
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
