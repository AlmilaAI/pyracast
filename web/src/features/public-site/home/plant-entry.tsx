"use client";

import { useRef, useState } from "react";
import type { Language } from "@/i18n/language";
import {
    clearChosenPlant,
    rememberChosenPlant,
    signUpPath,
} from "@/lib/sign-up-path";
import type { Plant } from "../match-plant";
import { usePlantSearch } from "../use-plant-search";
import { Icon } from "./icon";
import styles from "./home.module.css";

export type FinderCopy = {
    label: string;
    start: string;
    next: string;
    none: string;
    count: string;
    code: string;
};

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
    const [chosen, setChosen] = useState<Plant | null>(null);
    const field = useRef<HTMLInputElement>(null);
    const start = useRef<HTMLAnchorElement>(null);
    const finder = usePlantSearch("plant", false, (plant) => {
        setChosen(plant);
        start.current?.focus({ preventScroll: true });
    });
    const { matches, query } = finder;
    const listed = finder.visible && query.trim() !== "";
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
                            finder.search(event.target.value);
                        }}
                    />
                </div>
                <a
                    ref={start}
                    className={styles.button}
                    href={signUpPath(language, chosen?.eic)}
                    onClick={(event) => {
                        if (chosen)
                            return rememberChosenPlant(chosen.eic, chosen.name);
                        // A typed name needs a choice first, unless the list has nothing for it.
                        if (query.trim() && matches.length > 0) {
                            event.preventDefault();
                            if (matches.length === 1)
                                return finder.choose(matches[0]!);
                            field.current?.focus();
                            return;
                        }
                        clearChosenPlant();
                    }}
                >
                    {chosen ? copy.next : copy.start}
                </a>
                <p role="status" className={styles.sr}>
                    {listed && `${matches.length} ${copy.count}`}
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
                <button className={styles.button}>{copy.start}</button>
            </form>
        </>
    );
}
