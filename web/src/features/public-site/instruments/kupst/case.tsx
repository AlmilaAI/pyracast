"use client";

import {
    createContext,
    use,
    useReducer,
    useState,
    type Dispatch,
    type ReactNode,
} from "react";
import type { MarketRuleBook } from "@/lib/market-rules";
import { useCaseFragment, useToday } from "../case-actions";
import type { MarketHour } from "../market-days";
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

export function CaseProvider({
    book,
    day,
    prices,
    today: servedDay,
    children,
}: {
    book: MarketRuleBook;
    day: string;
    prices: MarketHour[];
    today: string;
    children: ReactNode;
}) {
    const [state, act] = useReducer(
        (before: State, action: Action) => reduce(book, before, action),
        null,
        () => startOf(book, { day, prices }, servedDay),
    );
    const today = useToday(servedDay);
    if (today !== state.today) act({ type: "today", day: today });
    const params = useCaseFragment();
    const [link, setLink] = useState({ params, opened: 0 });
    if (params && params !== link.params) {
        setLink({ params, opened: link.opened + 1 });
        const open = openLink(params, book);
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
