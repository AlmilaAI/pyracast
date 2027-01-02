"use client";

import {
    createContext,
    useContext,
    useEffect,
    useState,
    type ReactNode,
} from "react";
import type { Language } from "@/i18n/language";
import { publicPagePath } from "@/lib/public-paths";
import {
    clearChosenPlant,
    rememberChosenPlant,
    signUpPath,
} from "@/lib/sign-up-path";
import { LanguageLink } from "../language-link";
import type { Plant } from "../match-plant";

const ChosenPlantContext = createContext<
    readonly [Plant | null, (plant: Plant | null) => void] | null
>(null);

/** The plant found on this page or on the one in the other language, for every link around it. */
export function ChosenPlantProvider({ children }: { children: ReactNode }) {
    const value = useState<Plant | null>(null);
    const [, setChosen] = value;
    useEffect(() => {
        const address = new URL(window.location.href);
        const asked = address.searchParams.get("plant");
        if (!asked) return;
        address.searchParams.delete("plant");
        window.history.replaceState(null, "", address);
        void import("../licensed-plants.json").then(
            ({ default: plants }) => {
                const found = plants.find(({ eic }) => eic === asked);
                if (found) setChosen((chosen) => chosen ?? found);
            },
            () => undefined,
        );
    }, [setChosen]);
    return (
        <ChosenPlantContext.Provider value={value}>
            {children}
        </ChosenPlantContext.Provider>
    );
}

export function useChosenPlant() {
    const chosen = useContext(ChosenPlantContext);
    if (!chosen) throw new Error("The chosen plant is missing");
    return chosen;
}

type Carried = { eic: string; name?: string } | null;

/**
 * A link that hands this plant to sign-up, or none: the tab may still hold one from an earlier
 * visit. The address says so too, for a press before the script is there.
 */
export const signUpWith = (language: Language, plant: Carried) => ({
    href: signUpPath(language, plant?.eic ?? ""),
    onClick() {
        if (plant) rememberChosenPlant(plant.eic, plant.name);
        else clearChosenPlant();
    },
});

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
    return (
        <a
            className={className}
            {...signUpWith(language, unlisted ? null : chosen)}
        >
            {children}
        </a>
    );
}

/** To the page in the other language, with the plant found on this one. */
export function HomeLanguageLink({ to }: { to: Language }) {
    const [chosen] = useChosenPlant();
    return (
        <LanguageLink
            href={`${publicPagePath(to, "home")}?language=${to}${chosen ? `&plant=${chosen.eic}` : ""}`}
            language={to}
            label={to === "en" ? "EN, English" : "TR, Türkçe"}
        >
            {to.toUpperCase()}
        </LanguageLink>
    );
}
