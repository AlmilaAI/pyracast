"use client";

import { useState } from "react";
import {
    clearChosenPlant,
    rememberChosenPlant,
    signUpPath,
} from "@/lib/sign-up-path";
import type { Plant } from "./match-plant";
import { plantFinderCopy as copy } from "./plant-finder-copy";
import styles from "./plant-finder.module.css";
import { usePlantSearch } from "./use-plant-search";

const id = "last-plant";

/** The finder that closes the Turkish guide and calculator pages. */
export function PlantFinder() {
    const [chosen, setChosen] = useState<Plant | null>(null);
    const finder = usePlantSearch(id, true, setChosen);
    const { matches, visible, expanded } = finder;
    const signUp = signUpPath("tr");
    return (
        <div className={styles.finder}>
            <div
                className={styles.search}
                onBlur={(event) => {
                    if (!event.currentTarget.contains(event.relatedTarget))
                        finder.close();
                }}
            >
                <label htmlFor={id}>{copy.label}</label>
                <div className={styles.fieldWrap}>
                    <div className={styles.field}>
                        <svg
                            width="22"
                            height="22"
                            viewBox="0 0 24 24"
                            aria-hidden="true"
                            stroke="currentColor"
                            strokeWidth="1.8"
                            fill="none"
                        >
                            <circle cx="10" cy="10" r="7" />
                            <path d="M15 15l7 7" />
                        </svg>
                        <input
                            {...finder.input}
                            name={id}
                            placeholder={copy.placeholder}
                            value={
                                chosen
                                    ? chosen.name + " · " + chosen.province
                                    : finder.query
                            }
                            onFocus={(event) => {
                                event.target.select();
                                if (!chosen) finder.show();
                            }}
                            onClick={() => {
                                if (!chosen) finder.show();
                            }}
                            onChange={(event) => {
                                setChosen(null);
                                finder.search(
                                    event.target.value.split(" · ")[0]!,
                                );
                            }}
                        />
                        {(finder.query || chosen) && (
                            <button
                                type="button"
                                aria-label={copy.clear}
                                onClick={() => {
                                    clearChosenPlant();
                                    setChosen(null);
                                    finder.search("");
                                    document.getElementById(id)?.focus();
                                }}
                            >
                                ×
                            </button>
                        )}
                    </div>
                </div>
                <small className={styles.note}>
                    <a href={signUp} onClick={clearChosenPlant}>
                        {copy.notListed}
                    </a>
                </small>
                <p role="status" className={styles.sr}>
                    {visible && `${matches.length} ${copy.countUnit}`}
                </p>
                <div className={styles.results} hidden={!expanded}>
                    <div
                        role="listbox"
                        id={id + "s"}
                        aria-label={copy.label}
                        tabIndex={-1}
                    >
                        {visible &&
                            matches.map((plant, index) => (
                                <button
                                    type="button"
                                    tabIndex={-1}
                                    key={plant.eic}
                                    {...finder.option(index)}
                                    onMouseDown={(e) => e.preventDefault()}
                                    onClick={() => finder.choose(plant)}
                                >
                                    <strong>{plant.name}</strong>
                                    <small>
                                        {plant.province} · {plant.eic}
                                    </small>
                                </button>
                            ))}
                    </div>
                </div>
            </div>
            {chosen && (
                <div className={styles.selected} data-plant-selected="">
                    <p>{copy.approvedNote}</p>
                    <a
                        href={signUpPath("tr", chosen.eic)}
                        className={styles.action}
                        onClick={() =>
                            rememberChosenPlant(chosen.eic, chosen.name)
                        }
                    >
                        {copy.signUp} <span aria-hidden="true">→</span>
                    </a>
                </div>
            )}
            <a className={styles.fallback} href={signUp}>
                {copy.signUp}
            </a>
        </div>
    );
}
