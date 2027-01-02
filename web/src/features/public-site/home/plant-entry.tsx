"use client";

import {
    useEffect,
    useEffectEvent,
    useRef,
    useState,
    type ComponentProps,
} from "react";
import type { Language } from "@/i18n/language";
import { checkEic } from "@/lib/eic";
import { clearChosenPlant } from "@/lib/sign-up-path";
import { usePlantSearch } from "../use-plant-search";
import {
    signUpWith,
    takeHandedPlant,
    useChosenPlant,
    type ChosenPlant,
} from "./chosen-plant";
import { Icon } from "./icon";
import styles from "./home.module.css";

export type FinderCopy = {
    label: string;
    start: string;
    next: string;
    none: string;
    one: string;
    count: string;
    code: string;
    clear: string;
};

const longestWaitMs = 5000;

const lineOf = (...parts: string[]) => parts.join(" · ");
const nameOf = ({ name, province, eic }: ChosenPlant) =>
    name && province ? lineOf(name, province) : eic;

/** Takes what is typed to sign-up without a script; sign-up checks the code. */
function SignUpForm({
    language,
    children,
    ...form
}: ComponentProps<"form"> & { language: Language }) {
    return (
        <form method="get" action="/app/" {...form}>
            <input type="hidden" name="signup" value="1" />
            <input type="hidden" name="language" value={language} />
            {children}
        </form>
    );
}

/** Sign-up, with the plant when the visitor finds it. */
export function PlantEntry({
    language,
    copy,
}: {
    language: Language;
    copy: FinderCopy;
}) {
    const [chosen, setChosen] = useChosenPlant();
    const [held, setHeld] = useState(false);
    const field = useRef<HTMLInputElement>(null);
    const start = useRef<HTMLButtonElement>(null);
    const finder = usePlantSearch("plant", false, (plant) => {
        setChosen(plant);
        start.current?.focus({ preventScroll: true });
    });
    const { matches, query, loading } = finder;
    const listed = finder.visible && query.trim() !== "";
    const typed = checkEic(query);
    const signUp = signUpWith(
        language,
        chosen ?? (typed.kind === "accepted" ? { eic: typed.code } : null),
    );
    const begin = useEffectEvent(() => {
        const input = field.current!;
        const handed = takeHandedPlant();
        // A slow connection lets the visitor write before the script is there: that counts.
        if (input.value) {
            finder.search(input.value);
            if (document.activeElement !== input) finder.close();
            return;
        }
        if (!handed) return;
        setChosen({ eic: handed });
        void import("../licensed-plants.json").then(
            ({ default: plants }) => {
                const named = plants.find(({ eic }) => eic === handed);
                setChosen((chosen) =>
                    named && chosen?.eic === handed ? named : chosen,
                );
            },
            () => undefined,
        );
    });
    useEffect(() => begin(), []);
    function leave() {
        signUp.onClick();
        window.location.assign(signUp.href);
    }
    const goOn = useEffectEvent(() => {
        setHeld(false);
        if (loading) leave();
        else start.current!.click();
    });
    useEffect(() => {
        if (!held) return;
        const timer = setTimeout(goOn, loading ? longestWaitMs : 0);
        // Whatever the visitor does next takes the place of the press that waits.
        const signs = ["pointerdown", "keydown", "wheel", "pagehide"];
        const listening = new AbortController();
        for (const sign of signs)
            window.addEventListener(sign, () => setHeld(false), {
                capture: true,
                passive: true,
                signal: listening.signal,
            });
        return () => {
            clearTimeout(timer);
            listening.abort();
        };
    }, [held, loading]);
    return (
        <>
            <SignUpForm
                language={language}
                className={`${styles.find} ${styles.scripted}`}
                onSubmit={(event) => {
                    event.preventDefault();
                    // A typed name needs a choice first, unless the list has nothing for it.
                    const open = !chosen && query.trim() !== "";
                    const waits = open && loading && typed.kind === "refused";
                    setHeld(waits);
                    if (waits) return;
                    if (!open || matches.length === 0) leave();
                    else if (matches.length === 1) finder.choose(matches[0]!);
                    else field.current?.focus();
                }}
            >
                <div className={styles.entry}>
                    <Icon name="search" />
                    <input
                        {...finder.input}
                        ref={field}
                        name="plant"
                        aria-label={copy.label}
                        placeholder={copy.label}
                        spellCheck={false}
                        value={chosen ? nameOf(chosen) : query}
                        onFocus={(event) => {
                            event.target.select();
                            if (!chosen) finder.show();
                        }}
                        onBlur={finder.close}
                        onChange={(event) => {
                            setChosen(null);
                            setHeld(false);
                            finder.search(event.target.value);
                        }}
                    />
                </div>
                {chosen && (
                    <button
                        type="button"
                        className={styles.clear}
                        aria-label={copy.clear}
                        onClick={() => {
                            clearChosenPlant();
                            setChosen(null);
                            field.current?.focus();
                        }}
                    >
                        <Icon name="close" />
                    </button>
                )}
                <button
                    ref={start}
                    type="submit"
                    className={styles.button}
                    aria-busy={held}
                >
                    {chosen ? copy.next : copy.start}
                </button>
                <p role="status" className={styles.sr}>
                    {listed &&
                        `${matches.length} ${matches.length === 1 ? copy.one : copy.count}`}
                </p>
                <div className={styles.matches} hidden={!listed}>
                    {listed && matches.length === 0 && <p>{copy.none}</p>}
                    <div
                        id="plants"
                        role="listbox"
                        aria-label={copy.label}
                        tabIndex={-1}
                        hidden={!finder.expanded}
                    >
                        {matches.map((plant, index) => (
                            <button
                                key={plant.eic}
                                type="button"
                                tabIndex={-1}
                                {...finder.option(index)}
                                onMouseDown={(event) => event.preventDefault()}
                                onClick={() => finder.choose(plant)}
                            >
                                {lineOf(plant.name, plant.province, plant.eic)}
                            </button>
                        ))}
                    </div>
                </div>
            </SignUpForm>
            <SignUpForm
                language={language}
                className={`${styles.find} ${styles.unscripted}`}
            >
                <div className={styles.entry}>
                    <input
                        name="plant"
                        aria-label={copy.code}
                        placeholder={copy.code}
                        autoComplete="off"
                    />
                </div>
                <button type="submit" className={styles.button}>
                    {copy.start}
                </button>
            </SignUpForm>
        </>
    );
}
