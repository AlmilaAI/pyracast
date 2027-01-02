"use client";

import {
    createContext,
    useContext,
    useEffect,
    useMemo,
    useState,
    type ReactNode,
} from "react";
import {
    exampleDay,
    momentAt,
    withOutage,
    type ExampleDay,
    type Moment,
} from "./example-day";

type Example = ExampleDay & {
    now: Moment;
    /** Takes up the present minute; by itself `now` moves only from hour to hour. */
    readClock: () => void;
    /** True while the visitor tries an outage; `kwh` then holds its zeros. */
    outage: boolean;
    setOutage: (outage: boolean) => void;
};

const ExampleContext = createContext<Example | null>(null);

export function useExample() {
    const example = useContext(ExampleContext);
    if (!example) throw new Error("The example day is missing");
    return example;
}

const hourMs = 3_600_000;

const sameHour = (a: Moment, b: Moment) =>
    a.day === b.day && Math.floor(a.minute / 60) === Math.floor(b.minute / 60);

/**
 * Renders the server's moment first. A page left open or restored from the browser's cache
 * takes up the present hour; within the same hour it stays as it is, so nothing moves on load.
 */
export function ExampleProvider({
    initial,
    children,
}: {
    initial: Moment;
    children: ReactNode;
}) {
    const [now, setNow] = useState(initial);
    const [outage, setOutage] = useState(false);
    useEffect(() => {
        let timer = setTimeout(refresh);
        function refresh() {
            clearTimeout(timer);
            const date = new Date();
            const next = momentAt(date);
            setNow((shown) => (sameHour(shown, next) ? shown : next));
            timer = setTimeout(refresh, hourMs - (date.getTime() % hourMs));
        }
        window.addEventListener("pageshow", refresh);
        document.addEventListener("visibilitychange", refresh);
        return () => {
            clearTimeout(timer);
            window.removeEventListener("pageshow", refresh);
            document.removeEventListener("visibilitychange", refresh);
        };
    }, []);
    const day = useMemo(() => exampleDay(now.day), [now.day]);
    const example = useMemo(
        () => ({
            ...day,
            kwh: outage ? withOutage(day.kwh) : day.kwh,
            now,
            readClock: () => setNow(momentAt(new Date())),
            outage,
            setOutage,
        }),
        [day, now, outage],
    );
    return (
        <ExampleContext.Provider value={example}>
            {children}
        </ExampleContext.Provider>
    );
}
