"use client";

import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { Language } from "@/i18n/language";
import { checkEic } from "@/lib/eic";
import type { Plant } from "../match-plant";
import { usePlantSearch } from "../use-plant-search";
import { signUpWith, useChosenPlant } from "./chosen-plant";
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
};

const longestWaitMs = 5000;

const nameOf = ({ name, province, eic }: Plant) =>
    [name, province, eic].join(" · ");

/** Sign-up, with the plant when the visitor finds it. Without a script the EIC goes in a form. */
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
    const start = useRef<HTMLAnchorElement>(null);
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
    const takeTyped = useEffectEvent(() => {
        const input = field.current!;
        if (!input.value) return;
        finder.search(input.value);
        if (document.activeElement !== input) finder.close();
    });
    // A slow connection lets the visitor write before the script is there.
    useEffect(() => takeTyped(), []);
    const goOn = useEffectEvent(() => {
        setHeld(false);
        if (!loading) return start.current!.click();
        signUp.onClick();
        window.location.assign(signUp.href);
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
            <div className={`${styles.find} ${styles.scripted}`}>
                <div className={styles.entry}>
                    <Icon name="search" />
                    <input
                        {...finder.input}
                        ref={field}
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
                <a
                    ref={start}
                    className={styles.button}
                    href={signUp.href}
                    aria-busy={held}
                    onClick={(event) => {
                        // A typed name needs a choice first, unless the list has nothing for it.
                        const open = !chosen && query.trim() !== "";
                        const waits =
                            open && loading && typed.kind === "refused";
                        setHeld(waits);
                        if (!waits && !(open && matches.length > 0))
                            return signUp.onClick();
                        event.preventDefault();
                        if (matches.length === 1) finder.choose(matches[0]!);
                        else if (!waits) field.current?.focus();
                    }}
                >
                    {chosen ? copy.next : copy.start}
                </a>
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
                                {nameOf(plant)}
                            </button>
                        ))}
                    </div>
                </div>
            </div>
            <form
                className={`${styles.find} ${styles.unscripted}`}
                method="get"
                action="/app/"
            >
                <input type="hidden" name="signup" value="1" />
                <input type="hidden" name="language" value={language} />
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
            </form>
        </>
    );
}
