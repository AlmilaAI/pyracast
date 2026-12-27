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

export function CaseProvider({
    book,
    ready,
    children,
}: {
    book: MarketRuleBook;
    ready: ReadyPrices;
    children: ReactNode;
}) {
    const [state, act] = useReducer(
        (before: State, action: Action) => reduce(book, before, action),
        null,
        () => startOf(book, ready),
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
