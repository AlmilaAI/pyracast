"use client";

import { createContext, useContext, useState, type ReactNode } from "react";
import type { Language } from "@/i18n/language";
import {
    clearChosenPlant,
    rememberChosenPlant,
    signUpPath,
} from "@/lib/sign-up-path";
import type { Plant } from "../match-plant";

const ChosenPlantContext = createContext<
    readonly [Plant | null, (plant: Plant | null) => void] | null
>(null);

/** The plant found on this page, for every link to sign-up around it. */
export function ChosenPlantProvider({ children }: { children: ReactNode }) {
    return (
        <ChosenPlantContext.Provider value={useState<Plant | null>(null)}>
            {children}
        </ChosenPlantContext.Provider>
    );
}

export function useChosenPlant() {
    const chosen = useContext(ChosenPlantContext);
    if (!chosen) throw new Error("The chosen plant is missing");
    return chosen;
}

/** Hands this plant to sign-up, or none: the tab may still hold one from an earlier visit. */
export function carryPlant(plant: Plant | null) {
    if (plant) rememberChosenPlant(plant.eic, plant.name);
    else clearChosenPlant();
}

export function SignUpLink({
    language,
    className,
    unlisted = false,
    children,
}: {
    language: Language;
    className?: string;
    /** For plants that the finder's public list does not have. */
    unlisted?: boolean;
    children: ReactNode;
}) {
    const [chosen] = useChosenPlant();
    const plant = unlisted ? null : chosen;
    return (
        <a
            className={className}
            href={signUpPath(language, plant?.eic)}
            onClick={() => carryPlant(plant)}
        >
            {children}
        </a>
    );
}
